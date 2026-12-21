*This project has been created as part of the 42 curriculum by ana-pdos, samalves.*

# ft_irc

Internet Relay Chat or IRC is a text-based communication protocol on the Internet.
It offers real-time messaging that can be either public or private. Users can exchange
direct messages and join group channels.
IRC clients connect to IRC servers in order to join channels. IRC servers are connected
together to form a network.

## Description

This project implements an IRC server in C++98. Its goal is to understand how a network
server works: TCP sockets, non-blocking I/O, and serving many clients from one process
with a single `poll()`.

The server supports:

- **Registration:** connection password, nickname and username (`PASS`, `NICK`, `USER`)
- **Channels:** `JOIN`, `PART`, `WHO`
- **Messages:** `PRIVMSG` and `NOTICE`, to a user or a channel
- **Channel operators:** `KICK`, `INVITE`, `TOPIC` and `MODE` (`i`, `t`, `k`, `o`, `l`)
- **Connection:** `CAP`, `PING`, `PONG`, `QUIT`

## Instructions

Build the project with:

```bash
make
```

Run the server with:

```bash
./ircserv <port> <password>
```

Clean generated build files with:

```bash
make clean
make fclean
```

## Reference client

Our reference client is [HexChat](https://hexchat.github.io/). It is the client used
during evaluation, and the server is tested against it.

Install it on Ubuntu with:

```bash
sudo apt install hexchat
```

Start the server, then connect from HexChat's input box:

```text
/server 127.0.0.1 <port> <password>
```

Or add the server permanently in **HexChat → Network List**:

1. Click **Add** and name the network (for example, `ft_irc`).
2. Click **Edit** and set the server to `127.0.0.1/<port>`.
3. Untick **Use SSL for all the servers on this network**.
4. Set **Login method** to **Server password (/PASS password)** and enter the server password.
5. Click **Close**, then **Connect**.

To see every line HexChat sends and receives, open **Window → Raw Log**.

For quick tests without a client, `nc` works too (`-C` sends `\r\n` line endings):

```bash
nc -C 127.0.0.1 <port>
```

## Collaboration workflow

The `main` branch is protected. Work on a feature branch, push it to GitHub, and open
a pull request. The other contributor should review and approve the pull request before
it is merged. Do not push directly to `main`.

```bash
git switch -c feature/short-description
git push -u origin feature/short-description
```

Pull requests must build successfully with `make re` and must not include generated
files such as `ircserv`, object files, or dependency files.

## Resources

- [RFC 2811: Internet Relay Chat: Channel Management](https://www.rfc-editor.org/rfc/rfc2811)
- [RFC 2812: Internet Relay Chat: Client Protocol](https://www.rfc-editor.org/rfc/rfc2812)
- [Linux `poll` documentation](https://man7.org/linux/man-pages/man2/poll.2.html)
- [42 `ft_irc` subject](./en.subject.pdf)

### How AI was used

We used Claude and GitHub Copilot for these tasks:

| Task | Parts of the project |
|---|---|
| Understanding the subject and the RFCs, discussing implementation choices | Whole project |
| Writing code | Connecting the command dispatcher to the event loop, sending queued replies before closing a client, the `417` reply for long lines; help with the welcome replies, `NOTICE`, `INVITE`, and the `JOIN`/`PART` helpers |
| Writing tests | Integration tests in `tests/test_server.py` |
| Reviewing code and finding bugs | Pull requests, and checks against the subject |
| Project setup and documentation | Initial project files, collaboration workflow, `README.md`, `docs/` |

The project contributors reviewed and tested the AI-generated code and are responsible
for understanding all of it.
