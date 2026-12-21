#ifndef SERVER_HPP
# define SERVER_HPP

# include <string>
# include <vector>
# include <map>
# include <poll.h>

class Client;
class Channel;

// Max IRC message length, "\r\n" included (RFC 2812, section 2.3).
static const size_t	MAX_LINE_LEN = 512;

class Server
{
	private:
		int						_port;
		std::string				_password;
		int						_listenFd;	// -1 while no socket is open

		// Shown in replies: the prefix of every numeric, and 002-004.
		std::string				_serverName;
		std::string				_version;
		std::string				_creationDate;	// set when the Server is built

		// The single poll set: index 0 is the listening socket,
		// every other entry is a client socket.
		std::vector<pollfd>		_pollFds;
		// Every connected client, by socket fd. The Server owns them.
		std::map<int, Client *>	_clients;

		// Server owns the channels stored here.
		std::map<std::string, Channel *> _channels;

		// The server owns _listenFd: a copy would close the same fd twice.
		// Declared private and never implemented to forbid copying (C++98).
		Server(const Server &other);
		Server &operator=(const Server &other);

		void	closeListeningSocket();
		void	failListeningSocket(const std::string &step);

		void	acceptClient();
		bool	readFromClient(size_t index);
		void	processInput(Client &client, const char *data, size_t len);
        void	notifyDisconnect(Client &departing, const std::string &reason);
		// The one-argument overload uses the default disconnect reason.
        void	disconnectClient(size_t index);
		// The two-argument overload accepts a custom reason, such as a QUIT message.
        void	disconnectClient(size_t index, const std::string &reason);
		// Tells the client's channel members it quit, then removes it from
		// every channel (and invite list). Doing it twice is harmless.
		void	leaveAllChannels(Client &client, const std::string &reason);
		// A client is leaving (QUIT or end of input): it leaves its channels
		// now, but the socket stays open until its queued output is sent.
		// Returns false if it was disconnected at once (its poll entry erased).
		bool	closeAfterFlush(size_t index, const std::string &reason);
		void	handleLine(Client &client, const std::string &line);

		void	setPollOut(int fd, bool enable);
		bool	flushClient(size_t index);

	public:
		Server(int port, const std::string &password);
		~Server();

		// socket -> setsockopt -> fcntl -> bind -> listen.
		// Throws std::runtime_error on failure (the fd is closed first).
		void				initListeningSocket();

		// Runs the poll() loop until SIGINT/SIGTERM.
		// Throws std::runtime_error if poll() itself fails.
		void				run();

		void				sendToClient(Client &client, const std::string &msg);

		int					getPort() const;
		const std::string	&getPassword() const;
		int					getListenFd() const;

		// Used for nickname collision checks and message recipient lookup.
		// Returns NULL if not found; the caller must exclude itself when needed.
		Client				*findClientByNick(const std::string &nick, const Client *exclude = 0) const;
		// Finds a channel by name using ASCII case-insensitive comparison.
		Channel				*findChannelByName(const std::string &name) const;
		// Creates a channel; returns NULL if the name is already in use.
		// The caller must validate the name.
		Channel				*createChannel(const std::string &name);
		// Deletes an empty channel; returns false if missing or not empty.
		// Any pointers to a deleted channel become invalid.
		bool				removeEmptyChannel(const std::string &name);
		// Returns non-owning pointers to channels containing client.
		// Pointers become invalid when their channels are deleted.
		std::vector<Channel *> getChannelsForClient(Client &client) const;
		// Finds a safe channel by short name, without the leading '!'.
		// Returns NULL if none exists or if multiple channels match.
		// Sets ambiguous to true when multiple channels match.
		Channel				*findSafeChannelByShortName(const std::string &shortName, bool &ambiguous) const;
};

#endif
