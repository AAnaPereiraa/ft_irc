# ft_irc: Study Guide for the Evaluation

**Part 1** follows the evaluation scale: what they check, what to type, what to
answer. **Part 2** explains how the whole server works, from `./ircserv 6667 pw`
to Ctrl-C.

**Short on time?** Read Part 1, then sections 4, 6, 8, 10 and 12, then answer
section 18 out loud.

> Diagrams are Mermaid. They render on GitHub, and in VS Code with the
> Markdown preview (`Ctrl+Shift+V`) or a Mermaid preview extension.
>
> **Last updated:** Dec 21, 2026, to match `main` after PR #87 (only operators
> can `INVITE`).

There is also an [interactive study page](https://claude.ai/artifact/8avPGiciZQNtPE3sZx4Wxj),
but it's **out of date**. Trust this guide where they differ.

---

## Contents

**Part 1: Evaluation day**

- [A. What decides the grade](#a-what-decides-the-grade)
- [B. Before the evaluation](#b-before-the-evaluation)
- [C. The scale, step by step](#c-the-scale-step-by-step)
- [D. Known limits, and what to say](#d-known-limits-and-what-to-say)
- [E. Practise a small modification](#e-practise-a-small-modification)

**Part 2: How the server works**

1. [The big picture](#1-the-big-picture)
2. [Who owns what](#2-who-owns-what)
3. [Startup: arguments and the listening socket](#3-startup-arguments-and-the-listening-socket)
4. [The poll() loop](#4-the-poll-loop)
5. [Accepting clients](#5-accepting-clients)
6. [Reading: input buffering](#6-reading-input-buffering)
7. [Parsing a line into a Command](#7-parsing-a-line-into-a-command)
8. [Writing: output buffering and POLLOUT](#8-writing-output-buffering-and-pollout)
9. [The journey of one message, end to end](#9-the-journey-of-one-message-end-to-end)
10. [Disconnecting a client](#10-disconnecting-a-client)
11. [Shutdown: Ctrl-C to a clean exit](#11-shutdown-ctrl-c-to-a-clean-exit)
12. [Commands: dispatcher, registration, channels](#12-commands-dispatcher-registration-channels)
13. [Rules the code follows](#13-rules-the-code-follows)
14. [Code map](#14-code-map)
15. [Testing and CI](#15-testing-and-ci)
16. [Using a real client (HexChat, irssi)](#16-using-a-real-client-hexchat-irssi)
17. [Team workflow: branches, PRs, reviews](#17-team-workflow-branches-prs-reviews)
18. [Check yourself](#18-check-yourself)

---

# Part 1: Evaluation day

## A. What decides the grade

The scale has a few points that end the evaluation with **0**. Know these best.

| Check | If it fails | Where we stand |
|---|---|---|
| `README.md`: italic first line, Description, Instructions, Resources with AI use (which tasks, which parts) | 0 | Done (PR #82) |
| `Makefile`, compiles with the flags, C++, named `ircserv` | 0 | Done |
| Only **one** `poll()` in the code | 0 | `Server::run()` |
| No `accept` / `recv` / `send` before `poll()`, and `errno` never triggers an action after them | 0 | Section 13 |
| `fcntl` only as `fcntl(fd, F_SETFL, O_NONBLOCK)` | 0 | 2 calls: listening socket, each client |
| No crash or unexpected exit during the whole defence | 0 | See D for the known limits |
| Memory leaks | "Leaks" flag | valgrind clean in `make test` |
| You can't explain the code | "Can't support / explain code" flag | **Study the other person's half too** |

After those: Networking, Networking specials and Basic commands are yes/no, and
the channel operator commands are rated **0 to 5**, minus one point for each
feature that doesn't work. The bonus only counts if the mandatory part is perfect.

## B. Before the evaluation

- [ ] All PRs merged, and the final version pushed to the **Vogsphere** repository.
      Evaluators clone that one, not GitHub.
- [ ] Clone it into an **empty folder** and run `make`, then `make` again: the
      second one must say `Nothing to be done`.
- [ ] HexChat opens and connects on the computer you'll use. Have a backup
      (irssi, section 16).
- [ ] `make test FAST=1` passes on that clone.
- [ ] Both of you can explain every row in table A **without opening this guide**.
- [ ] Each of you can explain one command and one buffer the other person wrote.
- [ ] You agree on what to say about how AI was used, and it matches the README.

## C. The scale, step by step

Start the server with `./ircserv 6667 pw`. Lines you type are shown first; the
server's answers are the ones starting with `:ircserv` or `:nick!user@host`.

### C1. Basic checks

Show every socket call at once (comment lines are left out):

```bash
grep -nE '^[^/]*\b(poll|accept|recv|send|fcntl)\(' src/*.cpp
```

| They ask | Short answer |
|---|---|
| How many `poll()`? | "One, in `Server::run()`. It watches the listening socket and all clients, and runs on every turn of the loop." |
| Is `accept` / `recv` / `send` ever called without `poll()`? | "No. Each is called **once**, and only after `poll()` reported that socket: `POLLIN` for `accept` and `recv`, `POLLOUT` for `send`." |
| Where do you use `errno`? | "For error messages, for `poll()`'s own `EINTR`, and for `strtol` in `main`. Never after `accept`, `recv` or `send` to decide what to do." |
| What if `recv` returns -1? | "We disconnect the client. We don't retry." |
| Why non-blocking if you use `poll()`? | "The subject requires it, and it's a safety net: a call can never freeze the server, even if the socket's state changed after `poll()`." |
| You use `strerror`, `gmtime`, `strftime`, `strtol`: allowed? | "Yes, they're in the C++98 standard library (`<cstring>`, `<ctime>`, `<cstdlib>`). The subject allows everything in C++98." |

### C2. Networking

| Check | How to show it |
|---|---|
| Listens on all interfaces | `ss -ltn sport = :6667` shows `0.0.0.0:6667`. In the code: `INADDR_ANY`. You can also connect from another computer using your IP. |
| `nc` works | `nc -C 127.0.0.1 6667`, then the lines below |
| Reference client | **HexChat**: `/server 127.0.0.1 6667 pw` (section 16) |
| Several clients at once | HexChat plus two `nc` windows in the same channel. For a crowd: `python3 tests/test_server.py --no-valgrind ManyClients` (5,000 clients, about 15 s) |
| Channel messages reach everyone else | Send from each one. The sender gets nothing back: that's normal IRC |

**"How many clients can it handle?"** *"There's no fixed limit in our code. We
tested 5,000 at once, and 1,000 talking in the same channel, with no message lost.
The real limit is how many open files the system allows: one per client."*

```
PASS pw
NICK ana
USER ana 0 * :Ana
:ircserv 001 ana :Welcome to the Internet Relay Network ana!ana@127.0.0.1
...002, 003, 004
JOIN #t
:ana!ana@127.0.0.1 JOIN #t
:ircserv 353 ana = #t :@ana
:ircserv 366 ana #t :End of /NAMES list
PRIVMSG #t :hi all
```

### C3. Networking specials

| Test | Do this | Expected | Why it works |
|---|---|---|---|
| Partial command | `com` Ctrl-D `man` Ctrl-D `d` Enter | one `421 ana COMMAND :Unknown command` | `_inBuffer` keeps the pieces until `\n` (section 6) |
| Others still work meanwhile | Leave `com` unfinished, chat from another client | Messages arrive | Each client has its own buffer |
| Kill a client | `kill -9` its `nc`, or close the window | Others get `QUIT :Client disconnected`; new clients can connect | `recv()` returns 0 or -1 (section 10) |
| Kill `nc` with half a command | Type `PRIV`, Ctrl-D, then kill it | Same; the half line is dropped | It never got its `\n` |
| Suspend and flood | See below | Server doesn't block; all messages arrive after `fg` | `_outBuffer` keeps them (section 8) |

**Suspend and flood.** In terminal 1, register with `nc`, `JOIN #t`, then press
Ctrl-Z. In terminal 2:

```bash
(printf 'PASS pw\r\nNICK flood\r\nUSER f 0 * :f\r\nJOIN #t\r\n'
 yes 'PRIVMSG #t :flood' | head -n 50000; sleep 2) | nc 127.0.0.1 6667
```

Show that a third client can still connect and chat. Then type `fg` in terminal 1:
all the messages appear, in order. We tested this with 50,000 messages (16 MB).

What to say: *"The suspended client stops reading, so its socket fills up and
`poll()` stops reporting `POLLOUT` for it. Its messages wait in its own
`_outBuffer`. When it reads again, `POLLOUT` comes back and we send the rest."*

If they watch the memory: it grows during the flood and may stay high afterwards,
because `std::string` keeps its capacity for reuse. It's freed when the client
leaves, so it isn't a leak. Prove it with valgrind (section 15).

### C4. Basic commands: PRIVMSG with different parameters

| Type | Answer |
|---|---|
| `PRIVMSG bob :hello there` | bob gets `:ana!ana@127.0.0.1 PRIVMSG bob :hello there` |
| `PRIVMSG bob,#t :hi` | delivered to both |
| `PRIVMSG nobody :x` | `401 ... No such nick/channel` |
| `PRIVMSG #nochan :x` | `403 ... No such channel` |
| `PRIVMSG #t :x` when not in `#t` | `404 ... Cannot send to channel` |
| `PRIVMSG` | `411 ... No recipient given (PRIVMSG)` |
| `PRIVMSG bob` | `412 ... No text to send` |
| `PRIVMSG bob hello there` (no `:`) | `400 ... Too many parameters` |

**In `nc`, text with spaces needs a `:` in front.** HexChat adds it for you.
This also applies to `TOPIC`, `KICK` reasons and the real name in `USER`.

### C5. Channel operator commands (0 to 5)

Do each one first as a regular user (**bob**), then as the operator (**ana**, who
created `#t`). `carl` is outside the channel.

| Command | Regular user | Operator |
|---|---|---|
| `KICK #t carl :bye` | `482 You're not channel operator` | everyone in `#t` sees the KICK, carl too |
| `MODE #t +i` | `482` | carl's `JOIN #t` now gets `473` |
| `INVITE carl #t` | `482`, with or without `+i`; carl gets nothing | `341`; carl gets the INVITE and can join, even with `+i` |
| `MODE #t +t` | `482` | bob's `TOPIC #t :x` now gets `482` |
| `TOPIC #t :new` | allowed **without** `+t`, `482` with it | everyone sees the new topic |
| `MODE #t +k secret` | `482` | `JOIN #t` gets `475`; `JOIN #t secret` works |
| `MODE #t -k` | `482` | key removed; members see `MODE #t -k secret`. `MODE #t -k secret` works too |
| `MODE #t +l 2` | `482` | the third client gets `471` |
| `MODE #t -l` | `482` | limit removed |
| `MODE #t +o bob` | `482` | bob is an operator too |
| `MODE #t -o bob` | `482` | bob is a regular user again |
| `MODE #t` | shows the modes (`324`) | same |

Good to know:

- `TOPIC #t` with no text only **shows** the topic. `TOPIC #t :` clears it.
- An invitation lets you past `+i` only. The key (`+k`) and limit (`+l`) still apply.
- `MODE #t +k new` when a key exists gets `467`: remove the old one first.
- If the last operator leaves, nobody gets promoted. When everyone leaves, the
  channel is deleted, and the next person to `JOIN` creates it again as operator.

### C6. Bonus

We don't have a bot, so answer **No**. For file transfer, the server passes a
client's `DCC SEND` message on unchanged, and the file then goes directly between
the two clients. We haven't tested a real transfer with HexChat, so don't claim it
unless you've tried it.

## D. Known limits, and what to say

It's better to explain a limit than to be surprised by it. Delete a row once it's
fixed.

| Limit | What to say or do |
|---|---|
| `MODE #t -k wrong` also removes the key | "Only operators can do it, and they can see the key anyway with `MODE #t`." |
| `INVITE` is stricter than the RFC | "RFC 2812 only requires an operator on `+i` channels, but the subject lists INVITE as an operator command, so we always require one." |
| Anyone can `INVITE` to a channel that doesn't exist yet | "It has no operators to ask. It only sends a message; whoever joins first creates the channel." |
| `MODE #t i` (no sign) gets `461` | Always type `+` or `-`. |
| Usernames over 10 characters get `400`, so registration doesn't finish | Use a short username in `nc` and in HexChat. |
| Nicknames over 9 characters get `432` | RFC 2812 1.2.1: maximum 9 characters. |
| `NAMES`, `LIST`, `WHOIS` get `421` | The subject doesn't ask for them. `JOIN` already sends the names. |
| `MODE <your nick> +i` gets no answer | User modes aren't in the subject. |
| No size limit on `_outBuffer` | The scale wants a suspended client to get **all** stored messages, so we don't drop any. |
| The server gets slow with many thousands of clients | `setPollOut()` searches the client list for every queued message. With 10,000 clients all joining at once, it goes quiet for a few seconds, but loses nothing. |
| Out of memory outside a command handler | `dispatch()` catches errors in handlers. Elsewhere (for example adding to `_inBuffer`), the exception reaches `main`, which cleans up and exits with 1. |
| No open files left (check with `ulimit -n`; 1,024 allows about 1,000 clients) | `accept()` keeps failing, so the loop uses 100% CPU until a client leaves. Then it recovers. |

## E. Practise a small modification

The subject says you may be asked for a small change, done in a few minutes. Try
these on a throwaway branch, without help.

**Worked example: a `HELLO` command.** All in `src/Dispatcher.cpp`:

1. Declare the handler next to the others at the top:
   ```cpp
   static bool handleHello(Server &server, Client &client, const Command &command, const std::string &serverName);
   ```
2. Add it to the `commands[]` table:
   ```cpp
   {"HELLO", handleHello},
   ```
3. Write it (an unused parameter has no name, or `-Werror` stops the build):
   ```cpp
   static bool handleHello(Server &server, Client &client, const Command &, const std::string &serverName)
   {
       server.sendToClient(client, ":" + serverName + " NOTICE " + client.getNickname()
           + " :Hello, " + client.getNickname() + "!");
       return (true);
   }
   ```
4. `make`, register, type `HELLO`: `:ircserv NOTICE ana :Hello, ana!`

Before registration it gets `451` without extra code, because the dispatcher
already checks that for every command in the table.

| Try yourself | Where to look |
|---|---|
| Change the welcome message | `Reply::welcome()` |
| Any member may `INVITE` when the channel isn't `+i` (the RFC rule) | the `isOperator()` check in `ChannelHandler::handleInvite()` |
| New channels start with `+t` | the `Channel` constructor |
| `MODE #t i` without a sign means `+i` | `handleMode()`: the starting value of `sign`, set in two places |
| Print each client's nick when it disconnects | `Server::disconnectClient()`, **before** the `delete` |
| Allow longer nicknames | `handleNick()`, but also find every other place that assumes 9 |

---

# Part 2: How the server works

## 1. The big picture

ft_irc is one process with one thread. It never waits on a single client:
it asks the kernel, with **one `poll()` call**, "which of my sockets are
ready?", handles exactly those, and asks again.

```mermaid
flowchart LR
  subgraph Clients
    C1["HexChat / irssi"]
    C2["nc -C localhost 6667"]
    C3["another client"]
  end
  subgraph Kernel["Kernel (TCP)"]
    L["listening socket :6667"]
    S1["client socket fd 4"]
    S2["client socket fd 5"]
    S3["client socket fd 6"]
  end
  subgraph ircserv["ircserv (one thread)"]
    P["poll() loop - Server::run"]
    CL["Client objects: in/out buffers"]
    CMD["Command::parse"]
    H["Dispatcher + handlers"]
  end
  C1 --> S1
  C2 --> S2
  C3 --> S3
  L --> P
  S1 & S2 & S3 <--> P
  P <--> CL
  CL --> CMD --> H
  H -. queue replies .-> CL
```

The program has five phases:

| Phase | What happens | Code |
|---|---|---|
| 1. Validate | Check `argv`: exactly a port and a password | `main()` |
| 2. Construct | Store port and password, `_listenFd = -1`, server name, version, start date | `Server::Server()` |
| 3. Listen | `socket` → `setsockopt` → `fcntl` → `bind` → `listen` | `initListeningSocket()` |
| 4. **Loop** | `poll()`, then accept / read / write / disconnect | `run()` |
| 5. Clean up | Delete every `Channel`, close every fd, delete every `Client` | `Server::~Server()` |

```mermaid
flowchart TD
  A["main: validate argv"] -->|"bad input"| X["print error, return 1"]
  A --> B["Server server - port, password"]
  B --> C["initListeningSocket"]
  C -->|"a call returns -1"| F["failListeningSocket: save strerror, close fd, throw"]
  F --> Y["main catch: print Error, return 1"]
  C --> D["run: install signal handlers"]
  D --> L{"g_running?"}
  L -->|"yes"| P["poll - all fds, wakes at least once a second"]
  P --> E["handle every fd with revents != 0"]
  E --> L
  L -->|"no: Ctrl-C"| S["print Shutting down"]
  S --> Z["~Server: close and delete clients, close listen fd"]
```

---

## 2. Who owns what

| Thing | Owner | Created | Destroyed |
|---|---|---|---|
| Listening fd | `Server` (`_listenFd`) | `initListeningSocket()` | `~Server()` via `closeListeningSocket()` |
| Each client fd | `Server` | `accept()` in `acceptClient()` | `close()` in `disconnectClient()` or `~Server()` |
| Each `Client` object | `Server` (`_clients` map) | `new Client(fd, ip)` in `acceptClient()` | `delete` in `disconnectClient()` or `~Server()` |
| Input / output bytes | each `Client` (`_inBuffer`, `_outBuffer`) | `recv()` / `queueMessage()` | `extractLine()` / `consumeOutput()` |
| Each `Channel` object | `Server` (`_channels` map, by name) | first `JOIN` (`createChannel()`) | when its last member leaves, or `~Server()` |
| Channel membership | each `Channel`: **non-owning** `Client *` sets | `addMember()` | `removeMember()`; `disconnectClient()` removes the client from every channel **before** deleting it |

Key design points:

- **`Client` never closes its fd.** Only the `Server` does, so every fd is
  closed exactly once.
- **`Server` and `Client` cannot be copied.** Their copy constructor and
  `operator=` are declared `private` and never defined (the C++98 way to
  forbid copying). A copy would hold the same fd, so it would be closed twice.
- **`Client(int fd, const std::string &hostname)`**: the hostname is the
  client's IP address as text (`inet_ntoa()` in `acceptClient()`). It's used
  in the `nick!user@host` prefix of every message the client sends.
- **`Channel` can't be copied either**, and it never owns its members: the
  sets hold pointers to `Client` objects owned by the `Server`. That's why a
  client must be removed from every channel before it's deleted, otherwise
  the channel would keep a dangling pointer.

### The two containers the loop works on

They are kept in sync: a client is in **both or neither**.

**`std::vector<pollfd> _pollFds`**: what the kernel watches.

| index | fd | events (we set) | revents (kernel fills, example) |
|---|---|---|---|
| 0 | 3 (listening) | `POLLIN` | `POLLIN`: a connection is waiting |
| 1 | 4 | `POLLIN` | `0`: nothing happened |
| 2 | 5 | `POLLIN \| POLLOUT` | `POLLOUT`: can send the queued reply |
| 3 | 6 | `POLLIN` | `POLLIN`: data, or the client closed |

**`std::map<int, Client *> _clients`**: what the server knows about each
connection, by fd.

| key (fd) | value |
|---|---|
| 4 | `Client(4)`: `_inBuffer = "NICK al"`, `_outBuffer = ""` |
| 5 | `Client(5)`: `_inBuffer = ""`, `_outBuffer = ":ircserv 001 ana :Welcome...\r\n"` |
| 6 | `Client(6)` |

- fds 0, 1 and 2 are stdin, stdout and stderr, so the listening socket is
  usually 3 and clients start at 4.
- `POLLHUP`, `POLLERR` and `POLLNVAL` are always reported, even if you didn't
  ask for them in `events`.

---

## 3. Startup: arguments and the listening socket

### `main()`: argument validation

| Check | Rejects |
|---|---|
| `argc != 3` | missing or extra arguments |
| `argv[2][0] == '\0'` | empty password |
| `isDigit(argv[1])` | `abc`, `66a7`, `-1`, `""` |
| `strtol` + `errno == ERANGE` | `99999999999999999999` (overflow) |
| `1 <= port <= 65535` | `0`, `65536` |

Every rejection prints a message to `stderr` and returns 1. Then:

```cpp
Server server(port, password);
server.initListeningSocket();   // may throw
server.run();                   // may throw
```

wrapped in `try { ... } catch (const std::exception &e)`, which prints
`Error: ...` and returns 1. Because `server` lives inside the `try`, its
destructor always runs, even when an exception is thrown.

### `initListeningSocket()`: the five socket calls

| Call | Why |
|---|---|
| `socket(AF_INET, SOCK_STREAM, 0)` | Create an IPv4 TCP endpoint. Returns an fd. |
| `setsockopt(SO_REUSEADDR)` | Restart on the same port right away instead of waiting ~60 s (TIME_WAIT). Must come **before** `bind`. |
| `fcntl(fd, F_SETFL, O_NONBLOCK)` | Non-blocking, as the subject requires. The only allowed `fcntl` form. |
| `bind(INADDR_ANY, htons(port))` | Claim the port on every interface. `htons` puts the 2 bytes in network (big-endian) order; without it, 6667 becomes 2842. |
| `listen(SOMAXCONN)` | Become a passive socket: the kernel queues incoming connections (the *backlog*) until we `accept()` them. |

Then the listening fd is pushed as `_pollFds[0]` with `events = POLLIN`.

If any call returns -1, `failListeningSocket("bind")` (for example):

1. reads `strerror(errno)` **first**, because `close()` may overwrite `errno`,
2. closes the fd,
3. throws `std::runtime_error("bind: Address already in use")`.

---

## 4. The poll() loop

`run()` installs the signal handlers (section 11), then:

```cpp
while (g_running)
{
    poll(&_pollFds[0], _pollFds.size(), POLL_TIMEOUT_MS);   // 1000 ms
    // walk _pollFds by index and react to each revents
}
```

- `poll()` sleeps until an fd is ready, or **at most 1 second**. A timeout
  returns 0 with every `revents` at 0, so the walk does nothing and
  `g_running` is checked again. The server still uses no CPU while idle.
- **Why not `-1` (no timeout)?** If Ctrl-C arrives after the
  `while (g_running)` check but just before `poll()` starts sleeping, the
  signal doesn't interrupt that `poll()`. With no timeout the server would
  sleep forever. Waking once a second bounds that delay (#41). The usual fixes
  (self-pipe, `ppoll`, `signalfd`) aren't allowed by the subject.
- If `poll()` returns -1 with `errno == EINTR`, a signal interrupted it:
  `continue`, and `while (g_running)` notices Ctrl-C. Reading `errno` here is
  fine, because `poll()` isn't socket I/O.
- Any other `poll()` error throws.

### One pass through the poll set

```mermaid
flowchart TD
  I["i = 0"] --> Q{"i < _pollFds.size?"}
  Q -->|"no"| DONE["back to poll"]
  Q -->|"yes"| Z{"revents == 0?"}
  Z -->|"yes"| N["++i"]
  Z -->|"no"| LF{"listening fd?"}
  LF -->|"yes"| LE{"POLLERR / POLLHUP / POLLNVAL?"}
  LE -->|"yes"| TH["throw: listening socket broken"]
  LE -->|"no, POLLIN"| ACC["acceptClient"] --> N
  LF -->|"no: a client"| ER{"POLLERR or POLLNVAL?"}
  ER -->|"yes"| DC["disconnectClient - stay on i"]
  ER -->|"no"| IN{"POLLIN?"}
  IN -->|"yes"| RD["readFromClient"]
  RD -->|"false: client removed"| STAY["stay on i"]
  RD -->|"true"| OUT{"POLLOUT?"}
  IN -->|"no"| HU{"POLLHUP?"}
  HU -->|"yes"| DC
  HU -->|"no"| OUT
  OUT -->|"yes"| FL["flushClient"]
  FL -->|"false: client removed"| STAY
  FL -->|"true"| N
  OUT -->|"no"| N
  N --> Q
  DC --> Q
  STAY --> Q
```

| Flag in `revents` | On the listening fd | On a client fd |
|---|---|---|
| `POLLIN` | At least one connection is waiting: one `accept()` | Bytes arrived, or the client closed: one `recv()` |
| `POLLOUT` | never requested | The socket can take data: one `send()` from `_outBuffer` |
| `POLLHUP` | broken: throw and shut down | Connection gone. Checked **after** `POLLIN`, so final data is still read |
| `POLLERR` / `POLLNVAL` | broken: throw and shut down | Socket error or invalid fd: disconnect now |

A client can be readable **and** writable in the same pass. That's why there
is no `continue` after a successful read: `POLLOUT` is checked right after.

### The trap: why an index, and no `++i` after an erase

Say fd 5 (index 2) disconnects, and fd 6 behind it also has data waiting.
`erase()` shifts every later element one slot to the left:

```
before erase:   [0] fd 3   [1] fd 4   [2] fd 5   [3] fd 6
after erase:    [0] fd 3   [1] fd 4   [2] fd 6
```

- **Wrong (always `++i`):** fd 6 slides into slot 2, then `i` becomes 3.
  fd 6 is skipped this pass, and its data waits for the next `poll()`.
- **Right (stay on `i` after an erase):** slot 2 now holds fd 6, so it's
  handled in the same pass.

That's why `readFromClient()` and `flushClient()` return `false` when they
removed the client: the loop then doesn't `++i`.

The opposite case is `push_back()` in `acceptClient()`: it can
**reallocate** the vector, which invalidates any `pollfd &` or iterator you
were holding. An index survives both, so the loop never keeps a reference
across a call. New clients are added at the end with `revents == 0`, so the
current pass skips them.

---

## 5. Accepting clients

`acceptClient()` runs when the listening fd reports `POLLIN`. It accepts **one**
client:

```
fd = accept(listenFd)             -1 → return
fcntl(fd, F_SETFL, O_NONBLOCK)    fails → close(fd), return
ip = inet_ntoa(addr.sin_addr)     the client's IP as text, for its prefix
try:
    client = new Client(fd, ip)
    _clients[fd] = client
    _pollFds.push_back({fd, POLLIN})
catch (std::exception):           out of memory
    undo: erase from map, delete client, close(fd), return
print "Client connected: fd N from 1.2.3.4"
```

- **What if several clients connect at once?** The others stay in the kernel's
  queue. The next `poll()` reports `POLLIN` on the listening fd again at once,
  so each turn of the loop accepts one more. We tested 300 connections at once:
  all of them registered.
- **Why not loop until -1?** It works too, and we did that before. But then only
  the first `accept()` directly follows a `poll()`, and the last one always fails
  on purpose. The scale wants every `accept()` to come after `poll()`, so one per
  turn is easier to defend.
- **Why the try/catch?** `new`, the map insertion and `push_back` can all
  throw `std::bad_alloc`. Without the `catch`, the accepted fd would leak,
  and the map and the poll set could get out of sync.

---

## 6. Reading: input buffering

### Why a buffer is needed

TCP is a **byte stream**, not a message stream. One `recv()` can return:

| What the client sent | What one `recv()` may return |
|---|---|
| `NICK alice\r\n` | `NICK al` (half a message) |
| `NICK alice\r\nUSER a 0 * :A\r\n` | both messages glued together |
| `PRIVMSG #a :hello\r\n` | `PRIV`, then `MSG #a :hello\r\n` in the next `recv()` |

The subject tests exactly this: `nc -C` with `com`, Ctrl-D, `man`, Ctrl-D,
`d`, Enter must be rebuilt into one command.

### `readFromClient(i)`, step by step

```mermaid
flowchart TD
  R["recv - fd, buffer, 512"] -->|"-1: error"| D["disconnectClient, return false"]
  R -->|"0: client closed"| CF["closeAfterFlush"]
  R -->|"n > 0 bytes"| A["client.appendToBuffer - data, n"]
  A --> X{"client.extractLine - line?"}
  X -->|"yes: a full line"| H["handleLine - client, line"] --> QR{"QUIT requested?"}
  QR -->|"yes"| CQ["queue ERROR, closeAfterFlush"]
  QR -->|"no"| X
  X -->|"no: no newline left"| B{"bytes left >= 512?"}
  B -->|"yes"| D2["reply 417, discard the rest of that line, return true"]
  B -->|"no"| K["keep the partial line, return true"]
```

1. **One `recv()`** of up to 512 bytes. Only once per `POLLIN`: if more data
   is waiting, `poll()` reports `POLLIN` again on the next round.
2. **Append** the bytes to the client's `_inBuffer` with
   `append(data, len)`. The length matters: `recv()` doesn't add a `'\0'`, and
   the data may even contain `'\0'` bytes.
3. **Extract every complete line.** `extractLine()` searches for `'\n'`:
   - none found → returns `false`, and the buffer stays untouched;
   - found → copies everything before it (dropping a `'\r'` just before the
     `'\n'`), erases the line **and** its `'\n'` from the buffer, returns `true`.

   It accepts both `\r\n` (RFC) and a bare `\n` (some clients, and `nc`
   without `-C`).
4. **Whatever is left is a partial line**, kept for the next `recv()`.

### The 512-byte limit

RFC 2812 §2.3 (not the subject) says a message is at most **512 bytes,
`\r\n` included**, so 510 characters of content. The server enforces it in
two places:

| Situation | What happens | Where |
|---|---|---|
| 512 or more bytes are buffered with no `'\n'` | the client gets **`417 Input line was too long`**, and the rest of that line is thrown away up to its `'\n'` | `readFromClient()`, `Client::discardLongLine()` |
| a complete line is over 510 characters | `parse()` returns `PARSE_LINE_TOO_LONG`, and the client gets the same `417` | `Command::parse()`, `handleLine()` |

In both cases the client **stays connected** and its next line works normally.
We used to disconnect it, but HexChat sends a long `/msg` as one single line, so
a long message would have kicked the user out. The buffer still can't grow
forever: while `_discardingLine` is on, `appendToBuffer()` skips every byte until
the next `'\n'`.

`MAX_LINE_LEN = 512` is defined in `Server.hpp`.

---

## 7. Parsing a line into a Command

`handleLine()` ignores empty lines (the RFC says to) and calls
`Command::parse(line, cmd)`. The line arrives **without** its `\r\n`.

### IRC message grammar

```
[":" prefix " "] command [" " param]* [" :" trailing]
```

Example: `:alice!a@host PRIVMSG #chat :hello there`

| Part | Value | Getter |
|---|---|---|
| prefix | `alice!a@host` | `getPrefix()`, `hasPrefix()` |
| command | `PRIVMSG` | `getName()` |
| params | `#chat`, `hello there` | `getParams()` |
| trailing? | yes: the last param started with `:` | `hasTrailingParam()` |

The trailing parameter is the only one that may contain spaces. Everything
after ` :` is one parameter.

### What `parse()` checks

| Rule | Result if broken |
|---|---|
| More than 510 characters | `PARSE_LINE_TOO_LONG` |
| Empty, or contains `\r`, `\n` or `\0` | `PARSE_MALFORMED` |
| `:` prefix with nothing after it, or no command after it | `PARSE_MALFORMED` |
| Prefix contains a space, a control character or DEL | `PARSE_MALFORMED` |
| Command isn't all letters or exactly 3 digits (`NICK`, `001`) | `PARSE_MALFORMED` |
| More than 15 parameters | `PARSE_TOO_MANY_PARAMS` |
| Otherwise | `PARSE_SUCCESS` |

- Command names are converted to **uppercase**, so `nick` becomes `NICK`.
- Several spaces between parameters count as one.
- `parse()` fills a temporary `Command` and only copies it into `out` on
  success, so `out` is never half-filled.

What `handleLine()` does with the result:

| `parse()` returns | `handleLine()` does |
|---|---|
| `PARSE_SUCCESS` | `Dispatcher::dispatch(...)` runs the command (section 12) |
| `PARSE_LINE_TOO_LONG` | queues `417 Input line was too long` |
| `PARSE_MALFORMED`, `PARSE_TOO_MANY_PARAMS` | only logs it: RFC 2812 has no numeric for these |

```cpp
// Server::handleLine, the end
bool accepted;
Dispatcher::dispatch(*this, client, cmd, _serverName, _version, _creationDate, accepted);
```

---

## 8. Writing: output buffering and POLLOUT

### Why output needs a buffer too

`send()` may accept only **part** of what you give it: the kernel's send
buffer for that socket can be full, for example with a slow client or a big
burst of messages. The rest must wait. And you may only call `send()` after
`poll()` reported `POLLOUT`.

### The three steps

```mermaid
sequenceDiagram
  participant H as handler / server code
  participant C as Client
  participant S as Server
  participant K as Kernel
  H->>S: sendToClient - client, ":ircserv 001 ana ..."
  S->>C: queueMessage: _outBuffer += whole line + "\r\n"
  S->>S: setPollOut - fd, true
  Note over S: nothing is sent yet
  S->>K: poll
  K-->>S: fd POLLOUT: socket can take data
  S->>K: send - fd, whole _outBuffer
  K-->>S: returns n bytes accepted, maybe fewer
  S->>C: consumeOutput - n: erase the first n bytes
  alt _outBuffer now empty
    S->>S: setPollOut - fd, false
  else bytes left
    Note over S: POLLOUT stays on, the rest goes next round
  end
```

| Function | Job |
|---|---|
| `Client::queueMessage(msg)` | Builds `msg + "\r\n"` in a temporary string, then appends it in **one** step. Callers never add `\r\n` themselves, so no reply can forget it. |
| `Server::sendToClient(client, msg)` | Queues the message and turns `POLLOUT` on for that fd. |
| `Server::flushClient(i)` | Called only after `POLLOUT`: one `send()`, then `consumeOutput(sent)`. `-1` → disconnect. Empty buffer → `POLLOUT` off. |
| `Server::setPollOut(fd, on)` | Finds the fd's entry in `_pollFds` and adds or removes `POLLOUT` in `events`. |

**Why `POLLOUT` is only on while there's output:** a socket is writable
almost all the time. If `POLLOUT` were always on, `poll()` would return
immediately on every round with nothing to send: a busy loop at 100% CPU.

**Why only the sent bytes are erased:** if `send()` took 3 of 8 bytes, the
other 5 must go out next, in the same order. Erasing everything would lose
data, and erasing nothing would send the first 3 bytes twice.

**Why `queueMessage()` builds the line first (#57):** it used to do
`_outBuffer += msg` and then `_outBuffer += "\r\n"`. If memory ran out on the
second append, the buffer ended with half a message and no `\r\n`, and the
next reply would be glued to it. Building the full line in a temporary first
means a failure leaves `_outBuffer` exactly as it was: all or nothing.

**Broadcasts:** a channel message is queued once per member
(`Channel::sendToOtherMembers()` calls `sendToClient()` for each), so each
member's `POLLOUT` turns on and each gets its own copy at its own speed.

**Slow clients:** a client that stops reading never blocks the others. Its
socket fills up, `send()` takes fewer bytes or none, and the rest simply waits
in its `_outBuffer` (tested with a 4.8 MB flood, section 15). That queue has
no size limit; memory is released when the client disconnects.

**`SIGPIPE`:** sending to a client that already disconnected raises
`SIGPIPE`, which would kill the server. It's ignored (section 11), so
`send()` just returns -1 and the client is disconnected.

---

## 9. The journey of one message, end to end

`ana` (fd 4) and `bob` (fd 5) are both in `#chat`. Ana types `hi` in their
client, which sends `PRIVMSG #chat :hi`.

```mermaid
sequenceDiagram
  participant A as ana's client
  participant K as Kernel
  participant S as Server::run
  participant C as Client fd 4
  participant D as Dispatcher
  participant M as MessageHandler
  participant B as Client fd 5 - bob
  A->>K: "PRIVMSG #chat :hi\r\n"
  K-->>S: poll: fd 4 POLLIN
  S->>K: recv - fd 4
  S->>C: appendToBuffer, extractLine
  C-->>S: "PRIVMSG #chat :hi"
  S->>S: handleLine: Command::parse - SUCCESS
  S->>D: dispatch - server, client, cmd
  D->>D: registered? known command? find handler
  D->>M: handlePrivmsg
  M->>M: channel exists? ana is a member?
  M->>B: sendToOtherMembers: sendToClient - bob, ":ana!ana@127.0.0.1 PRIVMSG #chat :hi"
  Note over B: queued, POLLOUT on for fd 5. Nothing sent yet.
  K-->>S: poll: fd 5 POLLOUT
  S->>K: flushClient: send - fd 5
  S->>S: bob's buffer empty, POLLOUT off
  K->>B: bob's client shows "<ana> hi"
```

- **Ana gets nothing back.** IRC doesn't echo channel messages to the sender;
  their client already shows what they typed.
- **The prefix `ana!ana@127.0.0.1`** is added by the server
  (nick!user@host), so bob knows who sent it. A client can't fake it.
- Notice that nothing ever waits: every step either finishes at once or is
  left in a buffer until `poll()` says the next step can happen.

---

## 10. Disconnecting a client

### How the server notices

| Signal | Meaning |
|---|---|
| `recv()` returns 0 | The client closed the connection cleanly (FIN), or will send nothing more |
| `recv()` returns -1 | Connection error, for example a reset (RST) |
| `send()` returns -1 | The client is gone (`SIGPIPE` is ignored) |
| `POLLHUP` without `POLLIN` | Hang-up |
| `POLLERR` / `POLLNVAL` | Socket error / invalid fd |
| `QUIT` command | The client asks to leave |

A closed connection shows up as **readable**: `POLLIN`, then `recv()`
returns 0. That's how the server tells "client left" apart from "client sent
data".

### Two ways to close

| | `disconnectClient(i)` | `closeAfterFlush(i, reason)` |
|---|---|---|
| Used for | errors: `recv` / `send` returned -1, `POLLERR`, `POLLHUP` | `QUIT`, and `recv()` returned 0 |
| Queued replies | lost, nobody can receive them | sent first, then the socket is closed |

**`disconnectClient(i)`**, step by step:

1. **`leaveAllChannels()`** first calls `notifyDisconnect()`: if the client was
   registered, it collects every member of every channel they share into a
   `std::set` (so each person is in it once) and queues one
   `:nick!user@host QUIT :reason` to each.
2. Still in `leaveAllChannels()`: removes the client's **invitations** and
   **memberships**. A channel that becomes empty is deleted.
3. `delete` the `Client` and erase it from `_clients`.
4. `close(fd)`.
5. erase `_pollFds[i]`, so the loop must **not** `++i` (section 4).
6. print `Client disconnected: fd N`.

**`closeAfterFlush(i, reason)`** leaves the channels at once. If nothing is
queued, it disconnects. Otherwise it marks the client as closing, asks `poll()`
only for `POLLOUT` (no more reading), and `flushClient()` disconnects it once the
last byte is sent.

### The `QUIT` command

```
QUIT :bye all
ERROR :Closing Link: 127.0.0.1 (bye all)      ← to the client that quits
:ana!ana@127.0.0.1 QUIT :bye all              ← to everyone sharing a channel
```

`handleQuit()` runs **inside** `readFromClient()`'s line loop, so it must not
delete the client there: the loop would then use freed memory. It only calls
`client.requestQuit(reason)`. After each line, `readFromClient()` checks
`hasQuitRequest()`, queues the `ERROR` line and calls `closeAfterFlush()`.

**Why notify first?** The channel memberships tell us who to notify. After
step 2 they're gone.

**Why a `try`/`catch` in `notifyDisconnect()`?** Queuing can throw
`std::bad_alloc`. The cleanup must happen anyway, or the channels would keep a
pointer to a deleted `Client`.

**Why is it safe to queue to other clients here?** It only appends to their
`_outBuffer` and turns on `POLLOUT` in their entry. It never removes an entry
from `_pollFds`, so the loop's index stays valid.

### A client's whole life

```mermaid
stateDiagram-v2
  [*] --> Connected: accept, new Client, POLLIN
  Connected --> Connected: PASS / NICK / USER, other commands get 451
  Connected --> Registered: password ok + nick + user, 001-004 sent once
  Registered --> Registered: JOIN, PART, PRIVMSG, NOTICE, MODE, TOPIC, INVITE, KICK, WHO
  Connected --> Closing: QUIT or recv 0
  Registered --> Closing: QUIT or recv 0, members get QUIT
  Connected --> Gone: recv -1, send -1, POLLERR, POLLHUP
  Registered --> Gone: same, members get QUIT
  Closing --> Gone: last queued byte sent
  Gone --> [*]: delete Client, close fd, erase pollfd
```

---

## 11. Shutdown: Ctrl-C to a clean exit

```mermaid
sequenceDiagram
  participant U as You
  participant K as Kernel
  participant H as handleStopSignal
  participant S as run
  participant D as ~Server
  Note over S: sleeping in poll
  U->>K: Ctrl-C
  K->>H: deliver SIGINT
  H->>H: g_running = 0, nothing else
  K-->>S: poll returns -1, errno EINTR
  S->>S: continue, while g_running is now false
  S->>S: print Shutting down, return
  Note over S,D: main's try block ends, server goes out of scope
  D->>K: close and delete every client
  D->>K: close the listening fd
```

- Without a handler, SIGINT kills the process on the spot and **no
  destructor runs**: fds and memory are never released.
- The handler only sets a `volatile sig_atomic_t` flag. A signal can
  interrupt the program anywhere, even halfway through `new` or a `std::map`
  update, and writing that flag is the only thing guaranteed safe there. The
  real cleanup happens later, in normal code.
- `sa_flags = 0` (no `SA_RESTART`) makes `poll()` return -1 with `EINTR`
  instead of silently going back to sleep.
- `SIGTERM` does the same as `SIGINT`. `SIGPIPE` is set to `SIG_IGN`
  (`MSG_NOSIGNAL` is Linux-only, so it isn't used).
- If Ctrl-C lands just before `poll()` starts sleeping, `poll()` isn't
  interrupted, but its 1-second timeout ends it anyway (section 4).
- `~Server()` deletes the **channels first**, then the clients: a channel
  only holds pointers to clients, so deleting it never touches a client.
- No QUIT messages are sent at shutdown: `~Server()` doesn't go through
  `disconnectClient()`.

---

## 12. Commands: dispatcher, registration, channels

Mostly written by Sami, and connected to the loop in #24. The commands below
are the complete list in the dispatcher's table.

### The command flow

```mermaid
flowchart LR
  L["complete line"] --> P["Command::parse"]
  P -->|"too long"| E0["queue 417"]
  P -->|"other error"| I["log and ignore"]
  P -->|"success"| D["Dispatcher::dispatch"]
  D -->|"known, needs registration, client not registered"| E2["queue 451"]
  D -->|"unknown command"| E1["queue 421"]
  D --> HND["handler from the table"]
  HND --> R["Reply:: builds full IRC lines"]
  R --> Q["server.sendToClient - one or more clients"]
  Q --> O["POLLOUT, flushClient, send"]
  HND -->|"registration complete"| W["queue 001-004 once"]
```

### `Dispatcher`: the command table

`src/Dispatcher.cpp` has a table of `{ name, handler function }`:

| Command | Handler | Before registration? |
|---|---|---|
| `PASS`, `NICK`, `USER` | `Registration::handlePass/Nick/User` | ✅ allowed |
| `PING`, `PONG`, `QUIT`, `CAP` | `handlePing/Pong/Quit/Cap` in `Dispatcher.cpp` | ✅ allowed |
| `NOTICE` | `MessageHandler::handleNotice` | silently ignored |
| `JOIN`, `PART`, `MODE`, `TOPIC`, `INVITE`, `KICK`, `WHO` | `ChannelHandler::handle...` | ❌ `451` |
| `PRIVMSG` | `MessageHandler::handlePrivmsg` | ❌ `451` |
| anything else | none | `421 Unknown command` (registered or not) |

`dispatch()`:
1. rejects with `451` a known command that needs registration;
2. finds the handler and calls it; it returns `true` if the command was
   accepted;
3. if this was the last missing registration step, checks that nobody else took
   the nick meanwhile (`433` if so);
4. if `client.tryCompleteRegistration()` returns `true`, queues `001`–`004`;
5. catches any `std::exception` from a handler and logs it, so one bad
   command can't crash the server.

Every handler has the same signature:
`bool handler(Server &, Client &, const Command &, const std::string &serverName)`.

### Registration

| Step | Rule | Errors |
|---|---|---|
| `PASS <password>` | must be correct before registration can finish; a wrong password clears the accepted flag, and you may try again | `461` missing, `464` incorrect, `462` already registered |
| `NICK <nick>` | max 9 chars: letters, digits, `-` and the symbols of RFC 2812 2.3.1 (`[]\^_{}`...), not starting with a digit or `-` | `431` none given, `432` invalid, `433` in use, `464` password required |
| `USER <user> 0 * :<real name>` | username max 10 chars, no `@`; only once | `461`, `462`, `464`, `400` invalid username |

`PASS` normally comes first. One of `NICK` or `USER` may come before it, but the
second one gets `464 Password required`: without the password, registration
can't go any further.

Nicks are compared with IRC case rules: `ANA` = `ana`, and also `[` = `{`,
`]` = `}`, `\` = `|`, `~` = `^`. A client that hasn't given the password doesn't
reserve its nick, so nobody can block a name without knowing the password.

`NICK` and `USER` can come in either order. When all three are done,
`tryCompleteRegistration()` sets `_registered` and returns `true` **exactly
once**, and the dispatcher sends:

| Reply | Example |
|---|---|
| `001` | `:ircserv 001 ana :Welcome to the Internet Relay Network ana!ana@127.0.0.1` |
| `002` | `:ircserv 002 ana :Your host is ircserv, running version ircserv-1.0` |
| `003` | `:ircserv 003 ana :This server was created Wed Dec 16 2026 at 16:16:02 UTC` |
| `004` | `:ircserv 004 ana ircserv ircserv-1.0 * :*` (mode lists are placeholders) |

A registered client can change its nick: it and everyone who shares a channel
with it get `:old!user@host NICK :new`, once each.

### `CAP`, `PING` and `WHO`

The subject doesn't list them, but real clients send them by themselves:

| Client sends | We answer | Why |
|---|---|---|
| `CAP LS 302` | `:ircserv CAP * LS :` (an empty list) | "We have no extensions", so the client carries on |
| `PING abc` | `:ircserv PONG ircserv :abc` | The client measures lag and checks we're alive |
| `WHO #t` | one `352` per member, then `315` | HexChat asks after joining. `H@` marks an operator |

### `Reply`: building lines

`Reply::numeric(serverName, client, code, params, text)` builds
`:ircserv <code> <nick> <params> :<text>`. Before a nick is set, the target is
`*`. Replies never include `\r\n`: `queueMessage()` adds it.

### Channels: the `Channel` class

| Field | Meaning |
|---|---|
| `_name` | `#chat` (looked up case-insensitively: `#Chat` = `#chat`) |
| `_members`, `_operators`, `_invited` | `std::set<Client *>`, non-owning. An operator must be a member. |
| `_topic` | empty = no topic |
| `_inviteOnly` (`+i`), `_topicRestricted` (`+t`) | flags |
| `_key` (`+k`) | empty = no key; max 23 chars |
| `_userLimit` (`+l`) | 0 = no limit |

The first client to `JOIN` a new channel creates it and becomes its
operator (`@`). When the last member leaves, the channel is deleted.

### Channel commands

| Command | Does | Main errors |
|---|---|---|
| `JOIN #a,#b [key1,key2]` | joins, creates if needed; sends `JOIN` to all members, then topic (`332`) and names (`353`, `366`) to the joiner. `JOIN 0` leaves every channel. | `403`/`476` bad name, `471` full (`+l`), `473` invite-only (`+i`), `475` wrong key (`+k`), checked in that order |
| `PART #a [:reason]` | leaves; `PART` sent to all members, including the one leaving | `403`, `442` not on channel |
| `PRIVMSG <nick or #chan> :text` | sends to one user, or to every other member | `401` no such nick, `403`, `404` not a member, `411`, `412` |
| `NOTICE` | like `PRIVMSG`, but **never** gets an error reply (RFC 2812 3.3.2) | none |
| `TOPIC #a` / `TOPIC #a :new` | show (`331`/`332`) or change it; with `+t` only operators may change | `442`, `482` not operator |
| `INVITE nick #a` | invites (`341` to the inviter, `INVITE` to the target); only operators may invite, with or without `+i` | `401`, `442`, `443` already on channel, `482` |
| `KICK #a nick [:reason]` | operator removes a member; `KICK` sent to all members | `441` target not on channel, `442`, `482` |
| `MODE #a` | shows the modes (`324`); key and limit values only to members | `403` |
| `MODE #a +i-t+k+o+l ...` | changes modes; the change is sent to all members | `482`, `472` unknown mode, `461` missing parameter, `467` key already set |

Mode parameters: `+k <key>`, `+o <nick>` / `-o <nick>`, `+l <number>`.
For `-k` the key is **optional**, and its value isn't compared with the real key.
Without it, the server adds the old key to the announcement, so clients always see
`-k <key>`. If there is no key to remove, nothing happens.
`-l`, `+i`, `-i`, `+t`, `-t` take none. At most 3 modes with a parameter per
command. The whole mode string is checked first, so an unknown letter or a missing
parameter changes nothing. `MODE <your own nick> ...` (user modes, which irssi
sends after connecting) is silently ignored.

**Channel names** start with `#`, `&`, `+` or `!` (RFC 2811) and have at most 50
characters. In the evaluation, use `#`. The others are special: `+` channels have
no operators or modes, and `!` channels get a generated 5-character ID.

---

## 13. Rules the code follows

These are what evaluators check.

| Rule | How |
|---|---|
| One `poll()` for everything | The listening fd and every client fd are in the same set. Nothing else ever waits. |
| I/O only after readiness | One `accept()` or `recv()` per `POLLIN`, one `send()` per `POLLOUT`. Handlers only queue. |
| Every fd non-blocking | Exactly `fcntl(fd, F_SETFL, O_NONBLOCK)` on the listening fd and every accepted fd. |
| `errno` never drives I/O | `accept()` returning -1 just goes back to the loop. `recv()` / `send()` errors disconnect. `errno` is only read for messages, for `poll()`'s `EINTR` and for `strtol` in `main`. |
| Partial data handled | Per-client input buffer, lines cut on `\n`, leftovers kept. |
| Partial sends handled | Per-client output buffer, only sent bytes removed, `POLLOUT` only while needed. |
| Server owns every fd | Each fd is closed exactly once. `Server` and `Client` can't be copied. |
| No leaks on any exit | Errors, disconnects and Ctrl-C all end with valgrind showing no leaks and no open sockets (checked by `make test`). |
| Handlers never touch sockets | Handlers only call `sendToClient()`. Only `flushClient()` calls `send()`. |
| One bad command can't crash the server | `Dispatcher::dispatch()` catches every `std::exception` from a handler. |
| No dangling pointers | A client is removed from every channel before it's deleted; a channel is deleted when it becomes empty. |
| C++98 | `-std=c++98 -Wall -Wextra -Werror`. |

---

## 14. Code map

| File | Contents |
|---|---|
| `src/main.cpp` | Argument validation, `try` / `catch` around the server |
| `include/Server.hpp`, `src/Server.cpp` | Listening socket, `poll()` loop, accept, read, write, disconnect, signals; owns clients and channels |
| `include/Client.hpp`, `src/Client.cpp` | One connection: fd, IP, input and output buffers, registration state (password ok, nick, user, real name) |
| `include/Command.hpp`, `src/Command.cpp` | `Command::parse()`: prefix, command, params, trailing |
| `include/Dispatcher.hpp`, `src/Dispatcher.cpp` | Command table, `451` / `421`, `001`–`004`, `PING`, `PONG`, `QUIT`, `CAP`; catches handler exceptions |
| `include/Registration.hpp`, `src/Registration.cpp` | `PASS`, `NICK`, `USER` |
| `include/Reply.hpp`, `src/Reply.cpp` | Builds numeric replies and `001`–`004` |
| `include/Channel.hpp`, `src/Channel.cpp` | One channel: members, operators, invitations, topic, modes |
| `include/ChannelHandler.hpp`, `src/ChannelHandler.cpp` | `JOIN`, `PART`, `MODE`, `TOPIC`, `INVITE`, `KICK`, `WHO` |
| `include/MessageHandler.hpp`, `src/MessageHandler.cpp` | `PRIVMSG`, `NOTICE` |
| `tests/test_server.py` | Integration tests (section 15) |
| `.github/workflows/build.yml` | CI: `make re` and `make test` on every PR |

### `Server`

| Function | Job |
|---|---|
| `installSignalHandlers()` | SIGINT / SIGTERM set `g_running = 0`. SIGPIPE ignored. |
| `initListeningSocket()` | The five socket calls, then `_pollFds[0]` |
| `failListeningSocket(step)` | Save `strerror(errno)`, close the fd, throw |
| `run()` | `poll()` (1 s timeout), then walk the set by index and react to `revents` |
| `acceptClient()` | One `accept()`, then: non-blocking, IP to text, `new Client`, add the `pollfd` |
| `readFromClient(i)` | One `recv()`, append, extract and handle every line, `QUIT` check, `417` for a line that's too long |
| `handleLine(client, line)` | Skip empty lines, `parse()`, `417` or dispatch |
| `sendToClient(client, msg)` | Queue `msg` and turn `POLLOUT` on (handlers call this) |
| `setPollOut(fd, on)` | Add or remove `POLLOUT` in that fd's `events` |
| `flushClient(i)` | One `send()` after `POLLOUT`, erase only the sent bytes |
| `notifyDisconnect(client, reason)` | One `QUIT` to each member who shares a channel |
| `leaveAllChannels(client, reason)` | Notify, remove memberships and invitations, delete empty channels |
| `closeAfterFlush(i, reason)` | Leave the channels, send what's queued, then disconnect |
| `disconnectClient(i)` | Leave every channel, delete the `Client`, close the fd, erase the `pollfd` |
| `findClientByNick(nick)` | For `PRIVMSG`, `INVITE`, `KICK`, `NICK` collisions |
| `findChannelByName()`, `createChannel()`, `removeEmptyChannel()`, `getChannelsForClient()` | Channel storage for the handlers |
| `~Server()` | Delete every channel, close and delete every client, close the listening fd |

Members: `_port`, `_password`, `_listenFd`, `_pollFds`, `_clients`,
`_channels`, and `_serverName` (`ircserv`), `_version` (`ircserv-1.0`),
`_creationDate` (set at start-up, UTC) for the replies.

### `Client`

| Method | Job |
|---|---|
| `appendToBuffer(data, len)` | Add bytes from `recv()` to `_inBuffer` |
| `extractLine(line)` | Move one complete line out of `_inBuffer`, without its `\r\n` |
| `bufferSize()` | Bytes still waiting for their `'\n'` |
| `discardLongLine()` | Drop a line that's too long, including the part still to come |
| `requestQuit(reason)`, `hasQuitRequest()` | Set by `handleQuit()`, checked by `readFromClient()` |
| `startClosing()`, `isClosing()` | Only waiting for its last output to be sent |
| `queueMessage(msg)` | Build `msg + "\r\n"`, then append it in one step |
| `hasPendingOutput()`, `getOutBuffer()` | Inspect `_outBuffer` |
| `consumeOutput(n)` | Erase the first `n` bytes (the ones `send()` took) |
| `markPasswordAccepted()`, `setNickname()`, `setUserInfo()` | Registration state, set by the handlers |
| `tryCompleteRegistration()` | Returns `true` once, when password + nick + user are all set |
| `getNickname()`, `getUsername()`, `getHostname()`, `isRegistered()` | Used to build prefixes and check permissions |

### Loose ends in the code

`Reply::myInfo()` still sends `*` instead of real mode lists in `004`, with a
"Temporary placeholder" comment. HexChat and irssi connect fine with it.

---

## 15. Testing and CI

### By hand

```bash
make && ./ircserv 6667 pw
# in 2-3 other terminals:
nc -C localhost 6667
```

Register and chat (type each line, Enter after each):

```
PASS pw
NICK ana
USER ana 0 * :Ana
JOIN #test
PRIVMSG #test :hello
```

- Do the same in a second terminal with another nick: each sees the other's
  messages, and `JOIN` shows the names list with `@` for the operator.
- The subject test: type `com`, Ctrl-D, `man`, Ctrl-D, `d`, Enter. You get
  **one** reply, `421 COMMAND :Unknown command`, which proves the three
  pieces were joined into one line (and the name was uppercased).
- Ctrl-C a client: `Client disconnected: fd N`; the other members get
  `QUIT :Client disconnected`. With `QUIT :bye`, they get `bye` instead.
- Ctrl-C the server with clients connected: `Shutting down`, and every `nc`
  exits.

Leak check by hand (use a regular terminal: VS Code's terminal passes extra
fds to the program, shown as `<inherited from parent>`):

```bash
valgrind --track-fds=yes --leak-check=full ./ircserv 6667 pw
```

| Command | Shows |
|---|---|
| `ss -ltnp \| grep 6667` | Which process is listening on the port |
| `ss -tn sport = :6667` | Each client connection; `Send-Q` = bytes the kernel still holds for a slow client |
| `nc -C localhost 6667` | Connect as a client (`-C` sends `\r\n` on Enter) |

### Automated: `make test`

`tests/test_server.py` starts the real `./ircserv` and talks to it over TCP.
Everything runs twice: a **normal pass**, then a **valgrind pass** that
fails on leaks, memory errors or sockets left open. After each group the
server is stopped with SIGINT: it must still be alive and exit cleanly.

| Group | Checks |
|---|---|
| Arguments | Missing args, bad ports, empty password, port in use → exit 1 |
| Connections | 30 clients at once, a disconnect in the middle of the poll set, close mid-line, reset, 100 connect/close cycles |
| Input buffering | The subject's `com`/`man`/`d` test, data kept between `recv()`s, several commands in one send, bare `\n`, garbage lines |
| Line limit | 510 + `\r\n` accepted, 511 without `\n` kept, 512 without `\n` gets `417` and stays connected |
| Registration (+ review) | `PASS`/`NICK`/`USER` in any order, `001`–`004` once, `461`, `464`, `431`–`433`, `462`, `451`, `421`, NOTICE silent |
| Nick change | Everyone sharing a channel is told once; IRC case rules; collisions |
| PING / PONG, QUIT, flush before close | Tokens, quit reasons, queued replies sent before the socket closes |
| Parse errors | too-long line → `417`, malformed line ignored |
| Channels: JOIN / PART, MODE, INVITE, TOPIC, KICK (+ review) | Every command, its replies, its errors and permissions |
| Messages: PRIVMSG / NOTICE (+ review) | To a nick, to a channel, errors, NOTICE never answered |
| QUIT on disconnect | Members get one `QUIT`, even when sharing several channels; others get nothing |
| Fragmented input (#25, PR #59) | Commands cut across packets (even between `\r` and `\n`), 60 commands in one send, bad lines mixed with good ones |
| Multiple clients (#26, PR #60) | 10 clients chatting at once; a client that stops reading during a 4.8 MB flood doesn't block the others; it disconnects with output queued without leaking |
| Edge cases | Rare corners of registration, channels and messages |
| Stress | 30 clients in 5 channels, 300 channels created and deleted |
| Many clients | 5,000 clients at once (1,000 under valgrind), 1,000 in one channel (200 under valgrind): everyone gets every message exactly once, and everything is freed after they are all cut off |
| Shutdown | Ctrl-C and SIGTERM with clients connected → exit 0, nothing leaked |

There are **208 tests**. A skipped test counts as a failure, so nothing can be
missed silently.

**Mutation checks** (done by hand when writing tests): break the server on
purpose in a scratch copy and check the tests fail. For example, making
`extractLine()` drop unfinished lines makes 5 fragmented-input tests fail;
making client sockets blocking makes the slow-client test fail. A test that
passes on broken code proves nothing.

| Command | Does |
|---|---|
| `make test` | Both passes (~8 min). A valgrind report is printed only when something is wrong. |
| `make test FULL=1` | Also prints every valgrind report |
| `make test FAST=1` | Normal pass only (~2 min) |
| `python3 tests/test_server.py Topic` | Only the matching tests |
| `CLIENTS=10000 python3 tests/test_server.py --no-valgrind ManyClients` | The crowd test with more clients (~35 s) |

Every server and valgrind log is saved in `tests/.logs/` (ignored by git).

### CI: GitHub Actions

`.github/workflows/build.yml` runs on every pull request and on every push
to `main`. Each job gets a fresh Ubuntu machine:

| Job | Steps |
|---|---|
| `build` | checkout → `make re` |
| `test` | checkout → `make re` → install valgrind → `make test` |

The `test` job is stopped after 15 minutes, so a test that hangs can't block the PR.

If any step fails, the PR shows a red ❌. Click **Details** to see the
output.

---

## 16. Using a real client (HexChat, irssi)

The subject requires the server to work with a **reference client**. Ours is
**HexChat**, as the README says. irssi works too, and it's a good backup in a
terminal.

### HexChat

```
/server 127.0.0.1 6667 pw
/join #test
/msg bob hi
/topic new topic
/mode #test +k secret
/op bob
/invite bob #test
/kick bob bye
/quit see you
```

- **Window → Raw Log** shows every line sent and received. It's a great way to
  show an evaluator the real protocol.
- Turn off SSL if you add the server in the Network List.
- HexChat sends `CAP LS 302`, `MODE #test` and `WHO #test` by itself. We answer
  all three (section 12).

### irssi

```bash
./ircserv 6667 pw                 # terminal 1
irssi                             # terminal 2
```

In irssi:

```
/connect 127.0.0.1 6667 pw
/join #test
hello everyone                    (a channel message)
/msg bob hi                       (private message)
/topic #test new topic
/mode #test +t
/mode #test +k secret
/op bob                           (= MODE #test +o bob)
/invite bob #test
/kick bob bye
/quit see you
```

Add a second user with `nc -C localhost 6667` (section 15) to see the other
side.

irssi opens private messages in a separate window: press `Alt+2` to see it.

**What irssi sends by itself, and what it gets:**

| irssi sends | Our server |
|---|---|
| `CAP LS` (before `PASS`) | an empty `CAP LS` list |
| `MODE ana +i` after `001` | nothing: user modes are ignored |
| `MODE #test`, `WHO #test` after joining | `324`, then `352` and `315` |
| `PING ircserv` to measure lag | `PONG`, so the lag stays near 0 |
| `QUIT :see you` | `ERROR`, and the others see `see you` |

---

## 17. Team workflow: branches, PRs, reviews

```mermaid
flowchart LR
  M["main - protected"] -->|"git switch -c feature/x"| B["feature branch"]
  B -->|"commit, git push -u origin"| GH["branch on GitHub"]
  GH -->|"open PR"| PR["pull request"]
  PR --> CI["CI: build + test"]
  PR --> RV["review by the other person"]
  CI & RV -->|"green + approved"| MG["merge into main"]
  MG -->|"delete branch, git pull on main"| M
```

| Step | Command / where |
|---|---|
| Start from the latest `main` | `git switch main && git pull` |
| New branch | `git switch -c feature/short-description` |
| Save work | `git add ...` and `git commit` |
| Publish | `git push -u origin feature/short-description` |
| Open the PR | On GitHub, using `docs/pull_request_template.md` |
| Close issues on merge | `closes #8` in the PR description (not in commits) |
| After the merge | Delete the branch on GitHub, then `git switch main && git pull` and `git branch -d <branch>` |

- **`main` is protected:** no direct pushes. Every change goes through a PR,
  is reviewed by the other person (`CODEOWNERS` lists both), and must pass CI.
- **Branch prefixes:** `feature/` for new code, `fix/` for fixes, `ci/` for
  tests and CI, `docs/` for documentation, `chore/` for repo setup.
- **Tests** go on short branches from `main` (`test/fragmented-input`,
  `test/multiple-clients`), one per issue. The old long-lived `ci/tests`
  branch was deleted after its last merge.
- **Keep a branch up to date with `main`:** `git fetch origin` then
  `git merge origin/main` on the branch. GitHub can report a conflict or
  "out of date" for stacked PRs even when a local merge is clean (two
  merge bases); merging `main` into the branch fixes it.
- **Stacked branches:** a branch made from another unmerged branch carries
  that branch's commits into its PR. Merge the base PR first, or set the PR's
  base to that branch. Sami's channel PRs #42–#48 were a stack: each was
  merged in order, after merging `main` into it.
- **Division of work:** Ana does the transport layer (sockets, poll, buffers,
  disconnects). Sami does the protocol layer (parser, registration, commands,
  channels). Integration and testing are shared. See `docs/PROJECT_DIVISION.md`.

---

## 18. Check yourself

<details>
<summary>Why does the listening socket never receive chat messages?</summary>

Its only job is to accept connections. Each `accept()` returns a new fd for
that client, and all of that client's data goes through its own fd.
</details>

<details>
<summary>A client closes its terminal. Which flag does poll() report, and what does recv() return?</summary>

`POLLIN` (sometimes with `POLLHUP`), and `recv()` returns 0. Zero bytes means
the peer closed the connection.
</details>

<details>
<summary>Three clients connect at the same moment. We call accept() once per poll(). Are two of them lost?</summary>

No. They wait in the kernel's queue (the backlog). The next `poll()` reports
`POLLIN` on the listening fd again at once, so the next two turns of the loop
accept them.
</details>

<details>
<summary>Why is POLLIN checked before POLLHUP?</summary>

A client can send its last data and close at the same moment. Reading first
means that data is processed; a later `recv()` then returns 0 and
disconnects normally.
</details>

<details>
<summary>What would happen with ++i after disconnectClient(i)?</summary>

The element after the erased one shifts into slot `i` and is skipped for
this pass. Its event waits until the next `poll()`.
</details>

<details>
<summary>recv() returned "NICK al". What happens to those bytes?</summary>

They're appended to the client's `_inBuffer`. `extractLine()` finds no `'\n'`
and returns `false`, so nothing is parsed. The bytes wait in the buffer until
the next `recv()` brings `ice\r\n`, and then `NICK alice` is extracted.
</details>

<details>
<summary>One recv() returned two commands. How are both handled?</summary>

`readFromClient()` calls `extractLine()` in a `while` loop, so every complete
line in the buffer is handled, in order, before going back to `poll()`.
</details>

<details>
<summary>Why does append() take a length, instead of just the char buffer?</summary>

`recv()` doesn't add a `'\0'` at the end, and the data itself may contain
`'\0'` bytes. With the length, exactly the received bytes are copied. The
parser rejects lines containing `'\0'` later.
</details>

<details>
<summary>Where does the 512-byte limit come from, and what does the server do when it's exceeded?</summary>

RFC 2812 §2.3, not the subject: 512 bytes including `\r\n`. If 512+ bytes
pile up with no `'\n'`, the client gets `417` and the rest of that line is
thrown away. A complete line over 510 characters gets `417` too. The client stays
connected in both cases.
</details>

<details>
<summary>What does parse() return for ":alice PRIVMSG #a :hi there"?</summary>

`PARSE_SUCCESS`, with prefix `alice`, name `PRIVMSG`, params `#a` and
`hi there`, and `hasTrailingParam() == true`.
</details>

<details>
<summary>Why don't callers of queueMessage() add "\r\n"?</summary>

`queueMessage()` adds it itself, so no reply anywhere in the code can forget
the terminator.
</details>

<details>
<summary>Why is POLLOUT not always on?</summary>

A socket is writable almost all the time. With `POLLOUT` always on, `poll()`
would return immediately on every round with nothing to send: a busy loop
at 100% CPU.
</details>

<details>
<summary>send() accepted 3 of 8 bytes. What happens to the other 5?</summary>

`consumeOutput(3)` erases only the first 3. The other 5 stay at the front of
`_outBuffer`, and `POLLOUT` stays on, so they go out on the next `POLLOUT`,
in the same order.
</details>

<details>
<summary>Why can the signal handler only set a flag?</summary>

It can interrupt the program at any instruction, even halfway through a
`std::map` update or a `new`. Only writing a `volatile sig_atomic_t` is
guaranteed safe there. The real cleanup happens later, in normal code.
</details>

<details>
<summary>Why is SIGPIPE ignored?</summary>

`send()` to a client that already disconnected raises `SIGPIPE`, which kills
the process by default. Ignored, `send()` just returns -1 and the server
disconnects that client.
</details>

<details>
<summary>If a handler called <code>client.queueMessage()</code> directly, why might the reply never be sent?</summary>

Queuing alone doesn't turn `POLLOUT` on, and `flushClient()` only runs after
`POLLOUT`. That's why handlers always go through `server.sendToClient()`,
which does both.
</details>

<details>
<summary>Why do handlers call <code>sendToClient()</code> instead of <code>send()</code>?</summary>

`send()` may only be called after `poll()` reports `POLLOUT`, and it may take
only part of the data. `sendToClient()` just appends to the client's
`_outBuffer` and turns `POLLOUT` on; `flushClient()` sends when the socket is
ready. So no handler can ever block the server, and partial sends are handled
in one place.
</details>

<details>
<summary>Bob shares three channels with Ana and Ana's connection drops. How many QUIT lines does Bob get, and why?</summary>

One. `notifyDisconnect()` first collects the members of all of Ana's channels
into a `std::set<Client *>`, which keeps each client once, then sends to each
client in the set.
</details>

<details>
<summary>Why is the QUIT notice sent before Ana is removed from the channels?</summary>

The server finds who to notify by looking at Ana's channel memberships. Once
they're removed, that information is gone.
</details>

<details>
<summary>A client stops reading but stays connected while others flood the channel. Does the server freeze?</summary>

No. Every socket is non-blocking and `send()` only happens after `POLLOUT`. The
slow client's socket fills up, so `poll()` stops reporting `POLLOUT` for it,
and its messages wait in its `_outBuffer`. Everyone else keeps being served.
The memory is released when the client disconnects.
</details>

<details>
<summary>Why does <code>queueMessage()</code> build the full line in a temporary string first?</summary>

So a failed allocation leaves `_outBuffer` unchanged. Appending the message
and then `\r\n` separately could leave half a message without its line end,
and the next reply would be glued to it.
</details>

<details>
<summary>A client sends <code>JOIN #test</code> before <code>PASS</code>. What happens? And <code>FOO</code>?</summary>

`JOIN` is a known command that needs registration, so the dispatcher answers
`451 You have not registered` and never calls the handler. `FOO` is unknown,
so it gets `421 Unknown command`, registered or not.
</details>

<details>
<summary>Why can't the QUIT command just call <code>disconnectClient()</code> from its handler?</summary>

The handler runs inside `readFromClient()`'s `while (extractLine(...))` loop.
`disconnectClient()` deletes the `Client`, so the next loop step would use
freed memory, and the poll-set index would be wrong. So the handler only calls
`requestQuit()`, and `readFromClient()` closes the client after the line is done.
</details>

<details>
<summary>What happens to a channel's pointers when its last member disconnects?</summary>

`disconnectClient()` removes the client from every channel, and a channel
that becomes empty is deleted right there. No channel is left holding a
pointer to the deleted `Client`.
</details>

### Questions from the evaluation scale

<details>
<summary>The subject says "only 1 poll()". Yours runs thousands of times. Is that allowed?</summary>

Yes. It means one `poll()` in the code that handles every socket: listening,
reading and writing. It runs again on every turn of the main loop, because each
call only tells us what is ready at that moment.
</details>

<details>
<summary>Why may you check errno after poll() but not after recv()?</summary>

The rule is about socket I/O: using `errno == EAGAIN` to read or write again
would be a way around `poll()`. After `poll()` itself, `EINTR` only means that a
signal such as Ctrl-C interrupted the wait.
</details>

<details>
<summary>A client sends "PRIV" and its connection is cut. What happens to those bytes?</summary>

They never got a `'\n'`, so they were never parsed. `recv()` returns 0 or -1, the
client is removed, and its buffer is freed with it. No other client is affected.
</details>

<details>
<summary>Why does closing a client after QUIT take an extra step?</summary>

Its `ERROR` line, and maybe earlier replies, are still in `_outBuffer`, and we may
only `send()` after `POLLOUT`. `closeAfterFlush()` waits for that, then closes.
</details>

<details>
<summary>How does the server know that Ana is an operator?</summary>

`Channel` keeps a `std::set<Client *> _operators`. Creating the channel or `+o`
adds a client to it. `KICK`, `INVITE`, `MODE` changes and `TOPIC` with `+t` call
`isOperator()` and answer `482` if the client isn't in the set.
</details>

<details>
<summary>Carl is invited to a +i channel that also has a key. Can Carl join with just JOIN #t?</summary>

No, it gets `475`. The invitation only passes `+i`. Carl needs
`JOIN #t <key>`. The invitation is still there for the next try.
</details>

<details>
<summary>In MODE #t -k+o bob, how does the server know that "bob" isn't the key?</summary>

`handleMode()` reads the mode string twice. First it counts the parameters that are
**required** (`+k`, `+l`, `+o`, `-o`). Here that's one, for `+o`. Only what is left
over can belong to `-k`. Nothing is left, so `-k` uses the current key and `bob` goes
to `+o`. In `MODE #t -k+o secret bob` one is left over, so `-k` gets `secret`.
</details>

<details>
<summary>Who can change the topic?</summary>

Any member, unless `+t` is set. Then only operators can.
</details>

<details>
<summary>Why is a channel deleted when its last member leaves?</summary>

Otherwise empty channels would use memory forever, and old modes such as `+i` or a
key could lock everyone out. The next `JOIN` creates a fresh one.
</details>

<details>
<summary>Why std::map for clients but std::vector for pollfds?</summary>

`poll()` needs a plain array, and a vector's memory is contiguous
(`&_pollFds[0]`). For clients we look up by fd, which a map does directly.
</details>
