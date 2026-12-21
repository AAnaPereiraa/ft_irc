#include "Server.hpp"
#include "Client.hpp"
#include "Command.hpp"
#include "Dispatcher.hpp"
#include "Reply.hpp"
#include "Channel.hpp"

#include <sys/socket.h>
#include <netinet/in.h>
#include <arpa/inet.h>
#include <fcntl.h>
#include <unistd.h>
#include <csignal>
#include <cstring>
#include <cerrno>
#include <iostream>
#include <stdexcept>
#include <memory>
#include <utility>
#include <set>
#include <ctime>

// ---------------------------------------------------------------------------
// Signals
// ---------------------------------------------------------------------------

// Set to 0 by SIGINT/SIGTERM. A signal handler may only safely write to a
// volatile sig_atomic_t, so the handler just flips this flag and run()
// leaves its loop normally, letting destructors close every fd.
static volatile sig_atomic_t g_running = 1;

// How long poll() may sleep before run() checks g_running again.
// A signal handled after the `while (g_running)` check but before poll()
// starts does not interrupt it, so an infinite timeout could miss the
// shutdown and sleep forever. Waking once a second bounds that delay.
// (The usual fixes -- self-pipe, ppoll, signalfd -- are not allowed.)
static const int POLL_TIMEOUT_MS = 1000;

// QUIT reason when the client gave none. Built once at startup, so that
// disconnecting a client never needs new memory.
static const std::string DEFAULT_REASON = "Client disconnected";

static void handleStopSignal(int signum)
{
	(void)signum;
	g_running = 0;
}

static void installSignalHandlers()
{
	struct sigaction sa;

	std::memset(&sa, 0, sizeof(sa));
	sigemptyset(&sa.sa_mask);
	sa.sa_flags = 0;	// no SA_RESTART: poll() must return EINTR so we notice

	sa.sa_handler = handleStopSignal;
	if (sigaction(SIGINT, &sa, NULL) == -1 || sigaction(SIGTERM, &sa, NULL) == -1)
		throw std::runtime_error(std::string("sigaction: ") + std::strerror(errno));

	// send() to a client that already disconnected raises SIGPIPE, which
	// would kill the server. Ignore it; send() then just returns -1.
	sa.sa_handler = SIG_IGN;
	if (sigaction(SIGPIPE, &sa, NULL) == -1)
		throw std::runtime_error(std::string("sigaction: ") + std::strerror(errno));
}

// ---------------------------------------------------------------------------
// Construction / destruction
// ---------------------------------------------------------------------------

// Start time in UTC, for 003 RPL_CREATED.
static std::string currentDate()
{
	char		buffer[64];
	std::time_t	now = std::time(NULL);
	std::tm		*utc = std::gmtime(&now);

	if (utc == NULL || std::strftime(buffer, sizeof(buffer), "%a %b %d %Y at %H:%M:%S UTC", utc) == 0)
		return "unknown";
	return buffer;
}

Server::Server(int port, const std::string &password)
	: _port(port), _password(password), _listenFd(-1),
	  _serverName("ircserv"), _version("ircserv-1.0"), _creationDate(currentDate())
{}

Server::~Server()
{
	// Server owns the channels; delete them before deleting their clients.
    for (std::map<std::string, Channel *>::iterator it = _channels.begin(); it != _channels.end(); ++it)
    	delete it->second;
    _channels.clear();
	for (std::map<int, Client *>::iterator it = _clients.begin(); it != _clients.end(); ++it)
	{
		close(it->first);
		delete it->second;
	}
	_clients.clear();
	_pollFds.clear();
	closeListeningSocket();
}

// ---------------------------------------------------------------------------
// Listening socket
// ---------------------------------------------------------------------------

void Server::closeListeningSocket()
{
	if (_listenFd != -1)
	{
		close(_listenFd);
		_listenFd = -1;
	}
}

// Read errno before close(), because close() may overwrite it.
void Server::failListeningSocket(const std::string &step)
{
	std::string reason = std::strerror(errno);

	closeListeningSocket();
	throw std::runtime_error(step + ": " + reason);
}

void Server::initListeningSocket()
{
	// 1. Create an IPv4 TCP socket.
	_listenFd = socket(AF_INET, SOCK_STREAM, 0);
	if (_listenFd == -1)
		failListeningSocket("socket");

	// 2. Allow immediate restart on the same port (skip TIME_WAIT).
	//    Must be set before bind().
	int opt = 1;
	if (setsockopt(_listenFd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt)) == -1)
		failListeningSocket("setsockopt");

	// 3. Non-blocking, as the subject requires for every fd.
	if (fcntl(_listenFd, F_SETFL, O_NONBLOCK) == -1)
		failListeningSocket("fcntl");

	// 4. Bind to every local interface on the requested port.
	//    htonl/htons convert to network (big-endian) byte order.
	struct sockaddr_in addr;
	std::memset(&addr, 0, sizeof(addr));
	addr.sin_family = AF_INET;
	addr.sin_addr.s_addr = htonl(INADDR_ANY);
	addr.sin_port = htons(static_cast<uint16_t>(_port));

	if (bind(_listenFd, reinterpret_cast<struct sockaddr *>(&addr), sizeof(addr)) == -1)
		failListeningSocket("bind");

	// 5. Start accepting connections into the kernel's backlog queue.
	if (listen(_listenFd, SOMAXCONN) == -1)
		failListeningSocket("listen");

	// 6. The listening socket is always entry 0 of the poll set.
	pollfd entry;
	entry.fd = _listenFd;
	entry.events = POLLIN;	// readable = a connection is waiting in accept()
	entry.revents = 0;
	_pollFds.push_back(entry);
}

// ---------------------------------------------------------------------------
// Event loop
// ---------------------------------------------------------------------------

void Server::run()
{
	if (_listenFd == -1)
		throw std::logic_error("run() called before initListeningSocket()");

	installSignalHandlers();

	while (g_running)
	{
		// The one and only poll(): sleep until some fd is ready, or at most
		// POLL_TIMEOUT_MS. A timeout returns 0 with every revents at 0, so
		// the loop below does nothing and g_running is checked again.
		if (poll(&_pollFds[0], _pollFds.size(), POLL_TIMEOUT_MS) == -1)
		{
			if (errno == EINTR)	// interrupted by a signal: re-check g_running
				continue;
			throw std::runtime_error(std::string("poll: ") + std::strerror(errno));
		}

		// Walk by index: acceptClient() may push_back (reallocating the
		// vector) and disconnectClient() erases the current entry, which
		// shifts the next one into slot i -- so we only ++i when nothing
		// was removed. New clients land at the end with revents == 0.
		size_t i = 0;
		while (i < _pollFds.size())
		{
			const short revents = _pollFds[i].revents;

			if (revents == 0)
			{
				++i;
				continue;
			}

			if (_pollFds[i].fd == _listenFd)
			{
				// The listening socket itself broke: no new client can ever
				// connect again, so stop. The destructor closes every fd.
				if (revents & (POLLERR | POLLHUP | POLLNVAL))
					throw std::runtime_error("poll: error on listening socket");
				if (revents & POLLIN)
					acceptClient();
				++i;
				continue;
			}

			// Socket error or invalid fd: nothing useful left to do.
			if (revents & (POLLERR | POLLNVAL))
			{
				disconnectClient(i);
				continue;
			}

			// Read before handling POLLHUP: a client may send data and close
			// at once, and recv() returns 0 once that data is consumed.
			// Each handler returns false if it removed entry i, in which case
			// the next fd now sits in slot i and must not be skipped.
			if (revents & POLLIN)
			{
				if (!readFromClient(i))
					continue;
			}
			else if (revents & POLLHUP)
			{
				disconnectClient(i);
				continue;
			}

			// No `continue` after reading: the same round can also be
			// writable. POLLOUT is only set while output is pending.
			if (revents & POLLOUT)
			{
				if (!flushClient(i))
					continue;
			}

			++i;
		}
	}
	std::cout << "\nShutting down" << std::endl;
}

// ---------------------------------------------------------------------------
// Clients
// ---------------------------------------------------------------------------

// Called when the listening socket is readable. Accept one connection per
// poll(): if more are waiting, the next poll() reports POLLIN again at once,
// so no client is lost. Only the return value is checked, never errno.
void Server::acceptClient()
{
	struct sockaddr_in addr;
	socklen_t addrLen = sizeof(addr);

	int fd = accept(_listenFd, reinterpret_cast<struct sockaddr *>(&addr), &addrLen);
	if (fd == -1)
		return;

	if (fcntl(fd, F_SETFL, O_NONBLOCK) == -1)
	{
		std::cerr << "fcntl: " << std::strerror(errno) << std::endl;
		close(fd);
		return;
	}

	// Convert the accepted IPv4 address to text. inet_ntoa uses a static buffer,
	// so the address must be copied before another inet_ntoa call.
	const char *peerAddress = inet_ntoa(addr.sin_addr);
	// If conversion fails, report it and close the accepted socket.
	if (peerAddress == NULL)
	{
		std::cerr << "inet_ntoa: could not convert client address" << std::endl;
		close(fd);
		return;
	}

	pollfd entry;
	entry.fd = fd;
	entry.events = POLLIN;
	entry.revents = 0;

	// new, map insertion and push_back can all throw std::bad_alloc.
	// If any of them does, undo what was done so the fd is not leaked
	// and the map and poll set stay consistent with each other.
	Client *client = NULL;
	try
	{
		// Previously passed only fd; Client now copies the peer IP during construction.
		client = new Client(fd, peerAddress);
		_clients[fd] = client;
		_pollFds.push_back(entry);
	}
	catch (const std::exception &e)
	{
		_clients.erase(fd);
		delete client;		// delete NULL is a no-op
		close(fd);
		std::cerr << "accept: dropped client: " << e.what() << std::endl;
		return;
	}

	// Previously called inet_ntoa again; log the IP already stored in Client.
	std::cout << "Client connected: fd " << fd
			  << " from " << client->getHostname() << std::endl;
}

// Called only after poll() reported POLLIN for this client.
// Returns false if the client was disconnected (its entry was erased).
bool Server::readFromClient(size_t index)
{
	const int	fd = _pollFds[index].fd;
	char		buffer[512];

	ssize_t bytes = recv(fd, buffer, sizeof(buffer), 0);
	if (bytes == -1)	// error (e.g. connection reset): nothing can be sent
	{
		disconnectClient(index);
		return false;
	}
	if (bytes == 0)
	{
		// End of input: the client will send nothing more, but it may still
		// be reading (`nc -N`, shutdown(SHUT_WR)). Send what is queued for
		// it first. An unfinished line left in its buffer is dropped.
		return closeAfterFlush(index, DEFAULT_REASON);
	}

	// Storing or handling the data can run out of memory (std::bad_alloc).
	// Only this client is dropped, which also frees its buffers; the server
	// and everyone else carry on.
	Client *client = _clients[fd];
	try
	{
		processInput(*client, buffer, static_cast<size_t>(bytes));
	}
	catch (const std::exception &e)
	{
		std::cerr << "[fd " << fd << "] dropped: " << e.what() << std::endl;
		disconnectClient(index);
		return false;
	}

	// Closed here and not in processInput(): this may delete the client, so
	// it must stay outside the try block.
	if (client->hasQuitRequest())
		return closeAfterFlush(index, client->getQuitReason());
	return true;
}

// Stores the received bytes and handles every complete line. Stops at QUIT.
// Throws std::bad_alloc when out of memory; readFromClient() catches it.
void Server::processInput(Client &client, const char *data, size_t len)
{
	// 1. Append: never process the raw recv() chunk directly, it may be
	//    half a message or several messages glued together.
	client.appendToBuffer(data, len);

	// 2. Process every complete line currently in the buffer.
	std::string line;
	while (client.extractLine(line))
	{
		handleLine(client, line);

		// QUIT is handled after dispatch, before processing another line.
		// RFC 2812 3.1.7: the server acknowledges QUIT with ERROR. It is
		// queued after the replies to earlier lines, and all of it is sent
		// before the socket is closed.
		if (client.hasQuitRequest())
		{
			const std::string head = "ERROR :Closing Link: " + client.getHostname() + " (";
			const std::string &reason = client.getQuitReason();

			if (head.size() + 1 <= MAX_LINE_LEN - 2)
				sendToClient(client, head + reason.substr(0, MAX_LINE_LEN - 2 - head.size() - 1) + ")");
			return;
		}
	}

	// 3. Whatever is left is an incomplete line, kept for the next recv().
	//    A valid line is at most 512 bytes including "\r\n", so a leftover
	//    of 512+ bytes can never become valid. Reply 417 and drop that line,
	//    including the part still to come, so the buffer can't grow forever
	//    and the client stays connected (HexChat's /msg sends long text as
	//    a single line).
	if (client.bufferSize() >= MAX_LINE_LEN)
	{
		std::cerr << "[fd " << client.getFd() << "] line too long, discarded" << std::endl;
		sendToClient(client, Reply::numeric(_serverName, client, "417", "", "Input line was too long"));
		client.discardLongLine();
	}
}

// Handles one complete IRC line (terminator already stripped).
void Server::handleLine(Client &client, const std::string &line)
{
	// RFC 2812: empty messages are silently ignored.
	if (line.empty())
		return;

	Command					cmd;
	Command::ParseStatus	status = Command::parse(line, cmd);

	// A line over 510 characters (+ CRLF) gets 417. RFC 2812 has no
	// numeric for the other parse errors, so they are only logged.
	if (status == Command::PARSE_LINE_TOO_LONG)
	{
		try
		{
			sendToClient(client, Reply::numeric(_serverName, client, "417", "", "Input line was too long"));
		}
		catch (const std::exception &e)
		{
			std::cerr << "[fd " << client.getFd() << "] 417 not sent: " << e.what() << std::endl;
		}
		return;
	}
	if (status != Command::PARSE_SUCCESS)
	{
		std::cout << "[fd " << client.getFd() << "] parse error (" << status
				  << "): " << line << std::endl;
		return;
	}

	// Runs the handler; every reply is queued with sendToClient() and sent
	// when poll() reports POLLOUT. dispatch() catches handler exceptions.
	bool accepted;
	Dispatcher::dispatch(*this, client, cmd, _serverName, _version, _creationDate, accepted);
}

// Queues a message for a client and asks poll() to report when its socket
// is writable. Nothing is sent here: every send() happens in flushClient(),
// after poll() has said the socket can take data.
void Server::sendToClient(Client &client, const std::string &msg)
{
	client.queueMessage(msg);
	setPollOut(client.getFd(), true);
}

// Turns POLLOUT on or off in a client's poll entry. It is only on while
// output is pending: a socket is writable almost all the time, so leaving
// it on would wake poll() constantly with nothing to send (busy loop).
void Server::setPollOut(int fd, bool enable)
{
	for (size_t i = 0; i < _pollFds.size(); ++i)
	{
		if (_pollFds[i].fd != fd)
			continue;
		if (enable)
			_pollFds[i].events |= POLLOUT;
		else
			_pollFds[i].events &= ~POLLOUT;
		return;
	}
}

// Called only after poll() reported POLLOUT for this client.
// Returns false if the client was disconnected (its entry was erased).
bool Server::flushClient(size_t index)
{
	const int	fd = _pollFds[index].fd;
	Client		*client = _clients[fd];

	const std::string &out = client->getOutBuffer();
	if (out.empty())	// safety net: nothing to send, stop asking
	{
		if (client->isClosing())
		{
			disconnectClient(index);
			return false;
		}
		setPollOut(fd, false);
		return true;
	}

	// send() returns how many bytes the kernel accepted, which can be
	// fewer than out.size(). Only the return value is checked, never errno.
	ssize_t sent = send(fd, out.data(), out.size(), 0);
	if (sent == -1)
	{
		disconnectClient(index);
		return false;
	}

	client->consumeOutput(static_cast<size_t>(sent));
	if (!client->hasPendingOutput())
	{
		// A leaving client is closed as soon as its last byte is sent.
		if (client->isClosing())
		{
			disconnectClient(index);
			return false;
		}
		setPollOut(fd, false);	// all sent: back to POLLIN only
	}
	return true;
}

void Server::notifyDisconnect(Client &departing, const std::string &reason)
{
	if (!departing.isRegistered())
		return;

	try
	{
		// Collect each recipient once, even when multiple channels are shared.
		std::set<Client *> recipients;
		for (std::map<std::string, Channel *>::const_iterator channelIt = _channels.begin(); channelIt != _channels.end(); ++channelIt)
		{
			Channel &channel = *channelIt->second;
			if (!channel.hasMember(departing))
				continue;

			const std::set<Client *> &members = channel.getMembers();
			for (std::set<Client *>::const_iterator memberIt = members.begin(); memberIt != members.end(); ++memberIt)
			{
				if (*memberIt != &departing)
					recipients.insert(*memberIt);
			}
		}

        const std::string prefix = ":" + departing.getNickname() + "!" + departing.getUsername() + "@" + departing.getHostname();
        const std::string command = " QUIT :";

        if (prefix.size() + command.size() > MAX_LINE_LEN - 2)
        {
            std::cerr << "notifyDisconnect: QUIT prefix is too long" << std::endl;
            return;
        }

        std::string line = prefix + command;
        const std::string::size_type maxReason = MAX_LINE_LEN - 2 - line.size();

        line.append(reason, 0, maxReason);
        if (reason.size() > maxReason)
            std::cerr << "notifyDisconnect: QUIT reason truncated" << std::endl;

		for (std::set<Client *>::iterator recipientIt = recipients.begin(); recipientIt != recipients.end(); ++recipientIt)
			sendToClient(**recipientIt, line);
	}
	catch (const std::exception &e)
	{
		// Cleanup must continue even if a notification cannot be queued.
		std::cerr << "notifyDisconnect: QUIT notification failed: " << e.what() << std::endl;
	}
}

// Closes the client's socket, frees the Client and removes its poll entry.
void Server::disconnectClient(size_t index)
{
	disconnectClient(index, DEFAULT_REASON);
}

void Server::disconnectClient(size_t index, const std::string &reason)
{
	const int fd = _pollFds[index].fd;

	std::map<int, Client *>::iterator it = _clients.find(fd);
	if (it != _clients.end())
	{
		// Remove memberships before deleting the client to avoid dangling
		// pointers. A client closed by closeAfterFlush() already left them.
		leaveAllChannels(*it->second, reason);
		delete it->second;
		_clients.erase(it);
	}
	close(fd);
	_pollFds.erase(_pollFds.begin() + index);

	std::cout << "Client disconnected: fd " << fd << std::endl;
}

void Server::leaveAllChannels(Client &client, const std::string &reason)
{
	notifyDisconnect(client, reason);

	// Delete channels that become empty.
	std::map<std::string, Channel *>::iterator channelIt = _channels.begin();

	while (channelIt != _channels.end())
	{
		// Advance before erasing: erase invalidates the current iterator.
		std::map<std::string, Channel *>::iterator current = channelIt++;
		Channel *channel = current->second;
		channel->removeInvitation(client);

		if (channel->removeMember(client) && channel->isEmpty())
		{
			delete channel;
			_channels.erase(current);
		}
	}
}

bool Server::closeAfterFlush(size_t index, const std::string &reason)
{
	Client *client = _clients[_pollFds[index].fd];

	// Leave the channels now: members get the QUIT at once, and nothing
	// new is queued for this client while its output drains.
	leaveAllChannels(*client, reason);
	if (!client->hasPendingOutput())
	{
		disconnectClient(index, reason);
		return false;
	}

	// Stop reading (POLLIN off): only wait until the socket can take the
	// rest of the output. flushClient() disconnects it once all is sent;
	// a send() error or a reset socket disconnects it earlier.
	client->startClosing();
	_pollFds[index].events = POLLOUT;
	return true;
}

// ---------------------------------------------------------------------------
// Getters
// ---------------------------------------------------------------------------

int Server::getPort() const
{
	return _port;
}

const std::string &Server::getPassword() const
{
	return _password;
}

int Server::getListenFd() const
{
	return _listenFd;
}

static unsigned char foldIrcCaseCharacter(unsigned char c)
{
    if (c >= 'A' && c <= 'Z')
        return (c + ('a' - 'A'));

    if (c == '[')
        return ('{');
    if (c == ']')
        return ('}');
    if (c == '\\')
        return ('|');
    if (c == '~')
        return ('^');

    return (c);
}

static bool sameIrcCase(const std::string &first, const std::string &second)
{
    if (first.size() != second.size())
        return (false);

    for (std::string::size_type i = 0; i < first.size(); ++i)
    {
        if (foldIrcCaseCharacter(static_cast<unsigned char>(first[i]))
            != foldIrcCaseCharacter(static_cast<unsigned char>(second[i])))
            return (false);
    }
    return (true);
}

Client *Server::findClientByNick(const std::string &nick, const Client *exclude) const
{
    for (std::map<int, Client *>::const_iterator it = _clients.begin(); it != _clients.end(); ++it)
    {
        Client *client = it->second;

        if (client != exclude
            && !client->isClosing()
            && client->hasNickname()
            && (client->isRegistered() || client->hasAcceptedPassword())
            && sameIrcCase(client->getNickname(), nick))
            return (client);
    }
    return (NULL);
}

Channel *Server::findChannelByName(const std::string &name) const
{
    for (std::map<std::string, Channel *>::const_iterator it = _channels.begin();
         it != _channels.end(); ++it)
    {
        if (sameIrcCase(it->first, name))
            return (it->second);
    }
    return (NULL);
}

std::vector<Channel *> Server::getChannelsForClient(Client &client) const
{
    std::vector<Channel *> channels;

    for (std::map<std::string, Channel *>::const_iterator it = _channels.begin(); it != _channels.end(); ++it)
    {
        if (it->second->hasMember(client))
            channels.push_back(it->second);
    }

    return (channels);
}

Channel *Server::createChannel(const std::string &name)
{
    if (findChannelByName(name) != NULL)
        return (NULL);

    std::auto_ptr<Channel> channel(new Channel(name));

    if (!_channels.insert(std::make_pair(name, channel.get())).second)
        return (NULL);

    return (channel.release());
}

bool Server::removeEmptyChannel(const std::string &name)
{
    for (std::map<std::string, Channel *>::iterator it = _channels.begin();
         it != _channels.end(); ++it)
    {
        if (sameIrcCase(it->first, name))
        {
            if (!it->second->isEmpty())
                return (false);

            delete it->second;
            _channels.erase(it);
            return (true);
        }
    }
    return (false);
}

Channel *Server::findSafeChannelByShortName(const std::string &shortName, bool &ambiguous) const
{
    ambiguous = false;
    Channel *match = NULL;

    for (std::map<std::string, Channel *>::const_iterator it = _channels.begin(); it != _channels.end(); ++it)
    {
        const std::string &name = it->first;

        if (name.size() <= 6 || name[0] != '!')
            continue;

        bool validId = true;

        for (std::string::size_type i = 1; i <= 5; ++i)
        {
            char c = name[i];

            if (!((c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9')))
            {
                validId = false;
                break;
            }
        }

        if (!validId || !sameIrcCase(name.substr(6), shortName))
            continue;

        if (match != NULL)
        {
            ambiguous = true;
            return (NULL);
        }

        match = it->second;
    }

    return (match);
}
