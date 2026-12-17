#include "Client.hpp"

bool Client::hasAcceptedPassword() const
{
    return _passwordAccepted;
}

void Client::markPasswordAccepted()
{
    _passwordAccepted = true;
}

void Client::clearPasswordAccepted()
{
    _passwordAccepted = false;
}

bool Client::hasNickname() const
{
    return !_nickname.empty();
}

const std::string &Client::getNickname() const
{
    return _nickname;
}

void Client::setNickname(const std::string &nickname)
{
    _nickname = nickname;
}

bool Client::hasUserInfo() const
{
    return _hasUserInfo;
}

const std::string &Client::getUsername() const
{
    return _username;
}

const std::string &Client::getRealName() const
{
    return _realName;
}

void Client::setUserInfo(const std::string &username,
    const std::string &realName)
{
    _username = username;
    _realName = realName;
    _hasUserInfo = true;
}

bool Client::isRegistered() const
{
    return _registered;
}

bool Client::tryCompleteRegistration()
{
    if (_registered || !_passwordAccepted || _nickname.empty()
        || !_hasUserInfo)
        return false;

    _registered = true;
    return true;
}

void Client::requestQuit(const std::string &reason)
{
    _quitReason = reason.empty() ? "Client disconnected" : reason;
    _quitRequested = true;
}

bool Client::hasQuitRequest() const
{
    return (_quitRequested);
}

const std::string &Client::getQuitReason() const
{
    return (_quitReason);
}

void Client::startClosing()
{
    _closing = true;
}

bool Client::isClosing() const
{
    return (_closing);
}

Client::Client(int fd, const std::string &hostname)
    : _fd(fd), _hostname(hostname), _inBuffer(), _discardingLine(false), _outBuffer(),
      _nickname(), _username(), _realName(), _passwordAccepted(false),
      _hasUserInfo(false), _registered(false), _quitReason(),
      _quitRequested(false), _closing(false)
{}

// The Server closes the fd, so the Client does not.
Client::~Client()
{}

int Client::getFd() const
{
	return _fd;
}

const std::string &Client::getHostname() const
{
    return (_hostname);
}

void Client::appendToBuffer(const char *data, size_t len)
{
	// Still inside a line that was too long: skip up to its '\n'.
	if (_discardingLine)
	{
		size_t i = 0;
		while (i < len && data[i] != '\n')
			++i;
		if (i == len)
			return;				// the whole chunk belongs to the long line
		_discardingLine = false;
		data += i + 1;			// keep what follows its '\n'
		len -= i + 1;
	}

	// (data, len) and not just data: recv() does not null-terminate, and
	// the bytes may contain '\0' -- the parser rejects those later.
	_inBuffer.append(data, len);
}

void Client::discardLongLine()
{
	_inBuffer.clear();
	_discardingLine = true;
}

bool Client::extractLine(std::string &line)
{
	// Search for '\n' rather than "\r\n": the RFC requires "\r\n", but nc
	// and some clients send a bare "\n". Accepting both covers both cases.
	std::string::size_type newline = _inBuffer.find('\n');
	if (newline == std::string::npos)
		return false;	// incomplete: keep waiting for more bytes

	std::string::size_type end = newline;
	if (end > 0 && _inBuffer[end - 1] == '\r')
		--end;			// drop the '\r' of "\r\n"

	line = _inBuffer.substr(0, end);
	_inBuffer.erase(0, newline + 1);	// remove the line AND its '\n'
	return true;
}

size_t Client::bufferSize() const
{
	return _inBuffer.size();
}

void Client::queueMessage(const std::string &msg)
{
    std::string completeMessage(msg);
    completeMessage += "\r\n";
    _outBuffer += completeMessage;
}

bool Client::hasPendingOutput() const
{
	return !_outBuffer.empty();
}

const std::string &Client::getOutBuffer() const
{
	return _outBuffer;
}

void Client::consumeOutput(size_t count)
{
	// Only what was really sent is removed; the remainder stays queued
	// and goes out on a later POLLOUT, in the same order.
	_outBuffer.erase(0, count);
}
