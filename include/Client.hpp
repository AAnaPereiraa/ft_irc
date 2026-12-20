#ifndef CLIENT_HPP
# define CLIENT_HPP

# include <string>

// One connected client. The Server owns every Client: it creates one per
// accepted connection and deletes it (and closes the fd) on disconnect.
class Client
{
	private:
		int			_fd;

		// Stores the peer's textual IP for IRC prefixes; no DNS lookup is performed.
		std::string _hostname;

		// Bytes received but not yet processed. TCP is a byte stream, so one
		// recv() may hold half a message, several messages, or both. Data
		// stays here across poll() iterations until a full line has arrived.
		std::string	_inBuffer;

		// True after a line went over 512 bytes: everything up to the next
		// '\n' is the rest of that line and is thrown away, so its tail is
		// never run as a command.
		bool		_discardingLine;

		// Bytes queued for this client but not yet accepted by send().
		// send() may take only part of what we give it (the kernel's socket
		// buffer is full), so the rest waits here for the next POLLOUT.
		std::string	_outBuffer;

		std::string	_nickname;
		std::string	_username;
		std::string	_realName;
		bool		_passwordAccepted;
		bool		_hasUserInfo;
		bool		_registered;

		std::string	_quitReason;
        bool		_quitRequested;

		// Set when the client is leaving (QUIT or end of input). It has
		// already left its channels; the Server only keeps it until what
		// is queued in _outBuffer has been sent, then disconnects it.
		bool		_closing;

		// Not copyable: a copy would share the same socket fd.
		Client(const Client &other);
		Client &operator=(const Client &other);

	public:
		// Previously accepted only fd; now also copies the peer IP into the client.
		Client(int fd, const std::string &hostname);
		~Client();

		int		getFd() const;

		// Returns the stored peer IP without allowing the caller to modify it.
		const std::string	&getHostname() const;

		// Appends raw bytes from recv() to the input buffer.
		void				appendToBuffer(const char *data, size_t len);

		// If the buffer holds a complete line (ending in "\n" or "\r\n"),
		// moves it into `line` without its terminator, removes it from the
		// buffer and returns true. Otherwise leaves everything untouched
		// and returns false.
		bool				extractLine(std::string &line);

		// Bytes still waiting for their line terminator.
		size_t				bufferSize() const;

		// Drops the unfinished line in the buffer and ignores what is left
		// of it (everything up to and including the next '\n').
		void				discardLongLine();

		// Queues one IRC message. `msg` is given WITHOUT "\r\n": it is
		// appended here so no reply can ever forget its terminator.
		void				queueMessage(const std::string &msg);

		bool				hasPendingOutput() const;
		const std::string	&getOutBuffer() const;

		// Removes the first `count` bytes, i.e. the ones send() accepted.
		void				consumeOutput(size_t count);

		bool				hasAcceptedPassword() const;
		void				markPasswordAccepted();
		void				clearPasswordAccepted();
		bool				hasNickname() const;
		const std::string	&getNickname() const;
		void				setNickname(const std::string &nickname);
		bool				hasUserInfo() const;
		const std::string	&getUsername() const;
		const std::string	&getRealName() const;
		void				setUserInfo(const std::string &username, const std::string &realName);
		bool				isRegistered() const;
		bool				tryCompleteRegistration();
		void				requestQuit(const std::string &reason);
        bool				hasQuitRequest() const;
        const std::string	&getQuitReason() const;
		void				startClosing();
		bool				isClosing() const;
};

#endif
