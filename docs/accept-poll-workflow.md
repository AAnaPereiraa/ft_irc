# ft_irc: Complete Project Workflow

A study guide to the whole server: what happens from `./ircserv 6667 pw` to
Ctrl-C, how a message travels from a client's keyboard to the server and
back, which class owns what, and how the team builds, tests and merges it.

> Diagrams are Mermaid. They render on GitHub, and in VS Code with the
> Markdown preview (`Ctrl+Shift+V`) or a Mermaid preview extension.
>
> **Status markers:** 🚧 = not in `main` yet (open issue or PR).
> Everything without a marker is in the code now.
>
> **Last updated:** Dec 16, 2026, after #24 (dispatcher connected), the
> channel commands (#42–#48), the QUIT notice (#53) and #57. Open: PING/PONG
> (#54, PR #61), the QUIT command (#55), reference-client check (#28).

**Interactive study page** (same content, styled diagrams, and playgrounds
for the input and output buffers): https://claude.ai/artifact/8avPGiciZQNtPE3sZx4Wxj
(private: share it from the page's Share menu before sending the link to
anyone else)

---

## Contents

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
16. [Using a real client (irssi)](#16-using-a-real-client-irssi)
17. [Team workflow: branches, PRs, reviews](#17-team-workflow-branches-prs-reviews)
18. [Check yourself](#18-check-yourself)

---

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
| Each client fd | `Server` | `accept()` in `acceptClients()` | `close()` in `disconnectClient()` or `~Server()` |
| Each `Client` object | `Server` (`_clients` map) | `new Client(fd, ip)` in `acceptClients()` | `delete` in `disconnectClient()` or `~Server()` |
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
  client's IP address as text (`inet_ntoa()` in `acceptClients()`). It's used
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
  LE -->|"no, POLLIN"| ACC["acceptClients"] --> N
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
| `POLLIN` | Connections are waiting: `accept()` until -1 | Bytes arrived, or the client closed: one `recv()` |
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

The opposite case is `push_back()` in `acceptClients()`: it can
**reallocate** the vector, which invalidates any `pollfd &` or iterator you
were holding. An index survives both, so the loop never keeps a reference
across a call. New clients are added at the end with `revents == 0`, so the
current pass skips them.

---

## 5. Accepting clients

`acceptClients()` runs when the listening fd reports `POLLIN`:

```
loop:
    fd = accept(listenFd)             -1 → backlog is empty, return
    fcntl(fd, F_SETFL, O_NONBLOCK)    fails → close(fd), try the next one
    ip = inet_ntoa(addr.sin_addr)     the client's IP as text, for its prefix
    try:
        client = new Client(fd, ip)
        _clients[fd] = client
        _pollFds.push_back({fd, POLLIN})
    catch (std::bad_alloc):           out of memory
        undo: erase from map, delete client, close(fd)
        return                        retry on the next POLLIN
    print "Client connected: fd N from 1.2.3.4"
```

- **Why loop until -1?** Several clients can connect between two `poll()`
  calls, so one `POLLIN` can mean many waiting connections. Because the fd is
  non-blocking, `accept()` returns -1 when the queue is empty instead of
  freezing. We stop on the **return value**, never by checking `errno`.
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
  R["recv - fd, buffer, 512"] -->|"0: client closed / -1: error"| D["disconnectClient, return false"]
  R -->|"n > 0 bytes"| A["client.appendToBuffer - data, n"]
  A --> X{"client.extractLine - line?"}
  X -->|"yes: a full line"| H["handleLine - client, line"] --> X
  X -->|"no: no newline left"| B{"bytes left >= 512?"}
  B -->|"yes"| D2["print line too long, disconnect, return false"]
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
| 512 or more bytes are buffered with no `'\n'` | the client is **disconnected** (protection against flooding the buffer) | `readFromClient()` |
| a complete line is over 510 characters | `parse()` returns `PARSE_LINE_TOO_LONG`, the client gets **`417 Input line was too long`** and stays connected | `Command::parse()`, `handleLine()` |

The second case only happens with a bare `\n` ending: 511 characters +
`\n` is exactly 512 bytes, so it's extracted before the flood check. With
`\r\n` the same line would be 513 bytes and trigger the first case. A client
is only dropped when its buffer floods.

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
| `PARSE_LINE_TOO_LONG` | queues `417 ERR_INPUTTOOLONG` |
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

`ana` (fd 4) and `bob` (fd 5) are both in `#chat`. Ana types `hi` in her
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
  her client already shows what she typed.
- **The prefix `ana!ana@127.0.0.1`** is added by the server
  (nick!user@host), so bob knows who sent it. A client can't fake it.
- Notice that nothing ever waits: every step either finishes at once or is
  left in a buffer until `poll()` says the next step can happen.

---

## 10. Disconnecting a client

### How the server notices

| Signal | Meaning |
|---|---|
| `recv()` returns 0 | The client closed the connection cleanly (FIN) |
| `recv()` returns -1 | Connection error, for example a reset (RST) |
| `send()` returns -1 | The client is gone (`SIGPIPE` is ignored) |
| `POLLHUP` without `POLLIN` | Hang-up |
| `POLLERR` / `POLLNVAL` | Socket error / invalid fd |
| 512+ bytes buffered with no `'\n'` | Our flood protection (section 6) |

A closed connection shows up as **readable**: `POLLIN`, then `recv()`
returns 0. That's how the server tells "client left" apart from "client sent
data".

### `disconnectClient(i)`

1. **`notifyDisconnect(client)`**: if the client was registered, collect
   every member of every channel it's in into a `std::set` (so someone who
   shares 3 channels is in it once), and queue one
   `:nick!user@host QUIT :Client disconnected` to each (#53).
2. For every channel: remove the client's **invitation** and **membership**.
   A channel that becomes empty is deleted.
3. `delete` the `Client` and erase it from `_clients`.
4. `close(fd)`.
5. erase `_pollFds[i]`, so the loop must **not** `++i` (section 4).
6. print `Client disconnected: fd N`.

**Why notify first?** Step 1 needs the channel memberships to find who to
tell. After step 2 they're gone.

**Why a `try`/`catch` in `notifyDisconnect()`?** Queuing can throw
`std::bad_alloc`. The cleanup in steps 2–5 must happen anyway, or the
channels would keep a pointer to a deleted `Client`.

**Why is it safe to queue to other clients here?** It only appends to their
`_outBuffer` and turns on `POLLOUT` in their entry. It never removes an entry
from `_pollFds`, so the loop's index stays valid.

🚧 **An explicit `QUIT` command isn't handled yet (#55).** Today a client
that sends `QUIT :bye` stays connected until it closes the socket itself
(real clients do, right after). Members then get `Client disconnected`
instead of `bye`. Doing it properly needs care: the QUIT handler runs
**inside** `readFromClient()`'s line loop, so it must not delete the client
there (see the `TODO(QUIT)` in that function).

### A client's whole life

```mermaid
stateDiagram-v2
  [*] --> Connected: accept, new Client, POLLIN
  Connected --> Connected: PASS / NICK / USER, other commands get 451
  Connected --> Registered: password ok + nick + user, 001-004 sent once
  Registered --> Registered: JOIN, PART, PRIVMSG, NOTICE, MODE, TOPIC, INVITE, KICK
  Connected --> Gone: recv 0 or -1, POLLERR, POLLHUP, flood
  Registered --> Gone: same, members get QUIT
  Gone --> [*]: notify, leave channels, delete Client, close fd, erase pollfd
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

Written by Sami (#14–#23, #37, #38, #42–#48), connected to the loop by
#24.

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
| `PING`, `PONG`, `QUIT` | 🚧 none yet (#54, #55): no reply | ✅ allowed |
| `NOTICE` | `MessageHandler::handleNotice` | silently ignored |
| `JOIN`, `PART`, `MODE`, `TOPIC`, `INVITE`, `KICK` | `ChannelHandler::handle...` | ❌ `451` |
| `PRIVMSG` | `MessageHandler::handlePrivmsg` | ❌ `451` |
| anything else | none | `421 Unknown command` (registered or not) |

`dispatch()`:
1. rejects with `451` a known command that needs registration;
2. finds the handler and calls it; it returns `true` if the command was
   accepted;
3. if `accepted` and `client.tryCompleteRegistration()` returns `true`
   (this was the last missing step), queues `001`–`004`;
4. catches any `std::exception` from a handler and logs it, so one bad
   command can't crash the server.

Every handler has the same signature:
`bool handler(Server &, Client &, const Command &, const std::string &serverName)`.

### Registration

| Step | Rule | Errors |
|---|---|---|
| `PASS <password>` | must come first; a wrong password clears the accepted flag | `461` missing, `464` incorrect, `462` already registered |
| `NICK <nick>` | needs `PASS` first; max 9 chars: letters, digits, `-` and the symbols of RFC 2812 2.3.1 (`[]\^_{}`...), not starting with a digit or `-` | `464` password required, `431` none given, `432` invalid, `433` in use |
| `USER <user> 0 * :<real name>` | needs `PASS` first | `464`, `461`, `462` |

`NICK` and `USER` can come in either order. When all three are done,
`tryCompleteRegistration()` sets `_registered` and returns `true` **exactly
once**, and the dispatcher sends:

| Reply | Example |
|---|---|
| `001` | `:ircserv 001 ana :Welcome to the Internet Relay Network ana!ana@127.0.0.1` |
| `002` | `:ircserv 002 ana :Your host is ircserv, running version ircserv-1.0` |
| `003` | `:ircserv 003 ana :This server was created Wed Dec 16 2026 at 16:16:02 UTC` |
| `004` | `:ircserv 004 ana ircserv ircserv-1.0 * :*` (mode lists are placeholders) |

A registered client can change its nick: the server echoes
`:old!user@host NICK :new`.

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
| `JOIN #a,#b [key1,key2]` | joins, creates if needed; sends `JOIN` to all members, then topic (`332`) and names (`353`, `366`) to the joiner. `JOIN 0` leaves every channel. | `403`/`476` bad name, `471` full (`+l`), `473` invite-only (`+i`), `475` wrong key (`+k`) |
| `PART #a [:reason]` | leaves; `PART` sent to all members, including the one leaving | `403`, `442` not on channel |
| `PRIVMSG <nick or #chan> :text` | sends to one user, or to every other member | `401` no such nick, `403`, `404` not a member, `411`, `412` |
| `NOTICE` | like `PRIVMSG`, but **never** gets an error reply (RFC 2812 3.3.2) | none |
| `TOPIC #a` / `TOPIC #a :new` | show (`331`/`332`) or change it; with `+t` only operators may change | `442`, `482` not operator |
| `INVITE nick #a` | invites (`341` to the inviter, `INVITE` to the target); on a `+i` channel only operators may invite | `401`, `442`, `443` already on channel, `482` |
| `KICK #a nick [:reason]` | operator removes a member; `KICK` sent to all members | `441` target not on channel, `442`, `482` |
| `MODE #a` | shows the modes (`324`); key and limit values only to members | `403` |
| `MODE #a +i-t+k+o+l ...` | changes modes; the change is sent to all members | `482`, `472` unknown mode, `461` missing parameter, `467` key already set |

Mode parameters: `+k <key>`, `+o <nick>` / `-o <nick>`, `+l <number>`.
`-k`, `-l`, `+i`, `-i`, `+t`, `-t` take none. `MODE <your own nick> ...`
(user modes, which irssi sends after connecting) is silently ignored.

---

## 13. Rules the code follows

These are what evaluators check.

| Rule | How |
|---|---|
| One `poll()` for everything | The listening fd and every client fd are in the same set. Nothing else ever waits. |
| I/O only after readiness | `accept()` and `recv()` only after `POLLIN`, `send()` only after `POLLOUT`. Handlers only queue. |
| Every fd non-blocking | Exactly `fcntl(fd, F_SETFL, O_NONBLOCK)` on the listening fd and every accepted fd. |
| `errno` never drives I/O | `accept()` stops on a -1 return. `recv()` / `send()` errors disconnect. `errno` is only read for messages and for `poll()`'s `EINTR`. |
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
| `include/Dispatcher.hpp`, `src/Dispatcher.cpp` | Command table, `451` / `421`, `001`–`004`, catches handler exceptions |
| `include/Registration.hpp`, `src/Registration.cpp` | `PASS`, `NICK`, `USER` |
| `include/Reply.hpp`, `src/Reply.cpp` | Builds numeric replies and `001`–`004` |
| `include/Channel.hpp`, `src/Channel.cpp` | One channel: members, operators, invitations, topic, modes |
| `include/ChannelHandler.hpp`, `src/ChannelHandler.cpp` | `JOIN`, `PART`, `MODE`, `TOPIC`, `INVITE`, `KICK` |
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
| `acceptClients()` | `accept()` until -1. For each: non-blocking, IP to text, `new Client`, add the `pollfd` |
| `readFromClient(i)` | One `recv()`, append, extract and handle every line, flood check |
| `handleLine(client, line)` | Skip empty lines, `parse()`, `417` or dispatch |
| `sendToClient(client, msg)` | Queue `msg` and turn `POLLOUT` on (handlers call this) |
| `setPollOut(fd, on)` | Add or remove `POLLOUT` in that fd's `events` |
| `flushClient(i)` | One `send()` after `POLLOUT`, erase only the sent bytes |
| `notifyDisconnect(client)` | One `QUIT` to each member who shares a channel |
| `disconnectClient(i)` | Notify, leave every channel, delete the `Client`, close the fd, erase the `pollfd` |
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
| `queueMessage(msg)` | Build `msg + "\r\n"`, then append it in one step |
| `hasPendingOutput()`, `getOutBuffer()` | Inspect `_outBuffer` |
| `consumeOutput(n)` | Erase the first `n` bytes (the ones `send()` took) |
| `markPasswordAccepted()`, `setNickname()`, `setUserInfo()` | Registration state, set by the handlers |
| `tryCompleteRegistration()` | Returns `true` once, when password + nick + user are all set |
| `getNickname()`, `getUsername()`, `getHostname()`, `isRegistered()` | Used to build prefixes and check permissions |

### `TODO`s in the code

| Where | For |
|---|---|
| `readFromClient()` | `TODO(QUIT)`: stop the line loop safely once a command can disconnect the client (#55) |
| `Reply::myInfo()` | Replace the `*` placeholders in `004` with the real mode lists |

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
  `QUIT :Client disconnected`.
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
| Line limit | 510 + `\r\n` accepted, 511 without `\n` kept, 512 without `\n` disconnects |
| Registration (+ review) | `PASS`/`NICK`/`USER` in any order, `001`–`004` once, `461`, `464`, `431`–`433`, `462`, `451`, `421`, NOTICE silent, NICK change echoed |
| Parse errors | too-long line → `417`, malformed line ignored |
| Channels: JOIN / PART, MODE, INVITE, TOPIC, KICK (+ review) | Every command, its replies, its errors and permissions |
| Messages: PRIVMSG / NOTICE (+ review) | To a nick, to a channel, errors, NOTICE never answered |
| QUIT on disconnect | Members get one `QUIT`, even when sharing several channels; others get nothing |
| Fragmented input (#25, PR #59) | Commands cut across packets (even between `\r` and `\n`), 60 commands in one send, bad lines mixed with good ones |
| Multiple clients (#26, PR #60) | 10 clients chatting at once; a client that stops reading during a 4.8 MB flood doesn't block the others; it disconnects with output queued without leaking |
| Shutdown | Ctrl-C with clients connected → exit 0, nothing leaked |

**Groups that skip themselves.** Each channel group lists the commands it
needs (`commands = ("JOIN", "MODE")`). Before running, it sends each one with
no parameters: a command that exists always replies (`461`...). If one stays
silent, the whole group is skipped with the reason, for example `MODE not
implemented yet (#44)`. That kept `main` green while PRs landed in any
order.

**"(review)" groups** check what was asked in a PR review. They failed until
the fix landed.

**Mutation checks** (done by hand when writing tests): break the server on
purpose in a scratch copy and check the tests fail. For example, making
`extractLine()` drop unfinished lines makes 5 fragmented-input tests fail;
making client sockets blocking makes the slow-client test fail. A test that
passes on broken code proves nothing.

| Command | Does |
|---|---|
| `make test` | Both passes (~3 min). A valgrind report is printed only when something is wrong. |
| `make test FULL=1` | Also prints every valgrind report |
| `make test FAST=1` | Normal pass only (~45 s) |
| `python3 tests/test_server.py Topic` | Only the matching tests |

Every server and valgrind log is saved in `tests/.logs/` (ignored by git).

### CI: GitHub Actions

`.github/workflows/build.yml` runs on every pull request and on every push
to `main`. Each job gets a fresh Ubuntu machine:

| Job | Steps |
|---|---|
| `build` | checkout → `make re` |
| `test` | checkout → `make re` → install valgrind → `make test` |

If any step fails, the PR shows a red ❌. Click **Details** to see the
output.

---

## 16. Using a real client (irssi)

The subject requires the server to work with a **reference client**. We use
irssi. Tested with irssi 1.2.3 on Dec 16 (#28).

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

**What irssi sends by itself, and what it gets:**

| irssi sends | Our server | Effect |
|---|---|---|
| `CAP LS` (before `PASS`) | `421 Unknown command` | none: irssi carries on |
| `MODE ana +i` after `001` | silently ignored (user modes) | none |
| `MODE #test`, `WHO #test` after joining | `324`, and `421` for `WHO` | none visible |
| `PING ircserv` to measure lag | 🚧 no reply yet (#54, PR #61) | the status bar shows `Lag: 26 (??)` and growing; irssi disconnects after a few minutes |
| `QUIT :see you` | 🚧 ignored (#55) | irssi closes the socket itself; members see `Client disconnected` instead of `see you` |

**Before the evaluation:** once #54 and #55 are merged, repeat this session.
The lag should stay at 0, and `/quit` should show its reason to the others.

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
<summary>Why loop accept() until it returns -1, instead of calling it once?</summary>

Several clients can connect between two `poll()` calls, so one `POLLIN` on
the listening fd can mean many waiting connections. The fd is non-blocking,
so `accept()` returns -1 when the queue is empty instead of freezing.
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
pile up with no `'\n'`, the client is disconnected (flood protection). A
complete line over 510 characters is ignored by the parser.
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
which does both. (This was an open point when the plan was written; using
`sendToClient()` everywhere settled it.)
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
<summary>Why is the QUIT notice sent before Ana is removed from her channels?</summary>

The server finds who to notify by looking at Ana's channel memberships. Once
she's removed from the channels, that information is gone.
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
freed memory, and the poll-set index would be wrong. The client must be
marked, and disconnected after the loop (#55).
</details>

<details>
<summary>What happens to a channel's pointers when its last member disconnects?</summary>

`disconnectClient()` removes the client from every channel, and a channel
that becomes empty is deleted right there. No channel is left holding a
pointer to the deleted `Client`.
</details>
