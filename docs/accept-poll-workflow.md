# Accept / Poll Workflow

How the server runs from start to Ctrl-C: the listening socket, the single
`poll()` loop, how clients arrive, how their data is read and answered, how they
leave, and how shutdown frees everything. All the code described here is in
`src/Server.cpp`, with the buffers in `src/Client.cpp`.

For the IRC commands and the evaluation, see the full [study guide](study.md).

> The diagrams are Mermaid. They render on GitHub, and in VS Code with the
> built-in Markdown preview (`Ctrl+Shift+V`) or a Mermaid preview extension.

There is also an [interactive study page](https://claude.ai/artifact/8avPGiciZQNtPE3sZx4Wxj),
but it's **out of date**. Trust this document where they differ.

---

## 1. The whole program: five phases

| Phase | What happens | Code |
|---|---|---|
| Validate | port and password from `argv` | `main()` |
| Construct | store values, `_listenFd = -1` | `Server()` |
| Listen | `socket` → `bind` → `listen` | `initListeningSocket()` |
| **Loop** | `poll`, then react to events | `run()` |
| Clean up | delete channels, close every fd, delete clients | `~Server()` |

```mermaid
flowchart TD
  A["main: validate argv"] -->|"bad input"| X["print error, return 1"]
  A --> B["Server server(port, password)"]
  B --> C["initListeningSocket()"]
  C --> C1["socket(AF_INET, SOCK_STREAM)"]
  C1 --> C2["setsockopt(SO_REUSEADDR)"]
  C2 --> C3["fcntl(O_NONBLOCK)"]
  C3 --> C4["bind(INADDR_ANY, htons(port))"]
  C4 --> C5["listen(SOMAXCONN)"]
  C5 --> C6["push listen fd into _pollFds[0]"]
  C1 & C2 & C3 & C4 & C5 -->|"returns -1"| F["failListeningSocket: save strerror, close fd, throw"]
  F --> Y["main catch: print Error, return 1"]
  C6 --> D["run(): install signal handlers"]
  D --> L{"g_running?"}
  L -->|"yes"| P["poll(all fds, 1000 ms)"]
  P --> E["handle every fd with revents != 0"]
  E --> L
  L -->|"no, Ctrl-C"| S["print Shutting down"]
  S --> Z["~Server(): delete channels, close and delete clients, close listen fd"]
```

Every failure before the loop goes through one path: `failListeningSocket()`
reads `strerror(errno)` **before** `close()` (which may overwrite `errno`),
closes the fd, then throws. `main` catches it and prints `Error: ...`.

### The five socket calls

| Call | Why |
|---|---|
| `socket(AF_INET, SOCK_STREAM, 0)` | Create an IPv4 TCP endpoint. Returns an fd. |
| `setsockopt(SO_REUSEADDR)` | Restart on the same port right away instead of waiting ~60 s for TIME_WAIT. Must come **before** `bind`. |
| `fcntl(fd, F_SETFL, O_NONBLOCK)` | Non-blocking, as the subject requires. The only allowed `fcntl` form. |
| `bind(INADDR_ANY, htons(port))` | Claim the port on every interface. `htons` swaps the 2 bytes into network (big-endian) order; without it 6667 becomes 2842. |
| `listen(SOMAXCONN)` | Become a passive socket; the kernel queues incoming connections (the backlog) until `accept()`. |

---

## 2. The data the loop works on

Two containers, kept in sync. A client exists in **both or neither**.

**`std::vector<pollfd> _pollFds`**: what the kernel watches

| index | fd | events | revents (example, after poll) |
|---|---|---|---|
| 0 | 3 (listening) | `POLLIN` | `POLLIN`: new connection waiting |
| 1 | 4 | `POLLIN` | `0`: nothing happened |
| 2 | 5 | `POLLIN \| POLLOUT` | `POLLOUT`: we can send its queued reply |
| 3 | 6 | `POLLIN` | `POLLIN`: `recv()` will return 0 |

**`std::map<int, Client *> _clients`**: what the server knows about each connection

| key (fd) | value |
|---|---|
| 4 | `Client`: `_inBuffer = "NICK al"` (half a line), `_outBuffer = ""` |
| 5 | `Client`: `_inBuffer = ""`, `_outBuffer = ":ircserv 001 ana :Welcome..."` |
| 6 | `Client`: both buffers empty |

- `_inBuffer` holds received bytes until a full line has arrived.
- `_outBuffer` holds replies until the socket can take them.
- fds 0, 1, 2 are stdin, stdout, stderr, so the listening socket gets 3 and clients start at 4.
- You set `events`. The kernel fills `revents` every time `poll()` returns.
- `POLLHUP`, `POLLERR`, `POLLNVAL` are always reported even if you didn't ask for them.

---

## 3. One pass through the loop

```mermaid
flowchart TD
  P["poll() returns"] -->|"-1, errno EINTR"| R["continue: re-check g_running"]
  P -->|"-1, other errno"| T["throw: poll failed"]
  P -->|"0 (timeout) or more"| I["i = 0"]
  I --> Q{"i < _pollFds.size()?"}
  Q -->|"no"| DONE["back to top of loop"]
  Q -->|"yes"| Z{"revents == 0?"}
  Z -->|"yes"| N["++i"]
  Z -->|"no"| LF{"fd == listen fd?"}
  LF -->|"yes"| LE{"POLLERR, POLLHUP or POLLNVAL?"}
  LE -->|"yes"| TH["throw: listening socket broken"]
  LE -->|"no, POLLIN"| ACC["acceptClient()"] --> N
  LF -->|"no"| ER{"POLLERR or POLLNVAL?"}
  ER -->|"yes"| DC["disconnectClient(i), do not ++i"]
  ER -->|"no"| IN{"POLLIN?"}
  IN -->|"yes"| RD["readFromClient(i)"]
  RD -->|"true"| OUT{"POLLOUT?"}
  RD -->|"false: disconnected"| DC2["do not ++i"]
  IN -->|"no"| HU{"POLLHUP?"}
  HU -->|"yes"| DC
  HU -->|"no"| OUT
  OUT -->|"no"| N
  OUT -->|"yes"| FL["flushClient(i)"]
  FL -->|"true"| N
  FL -->|"false: disconnected"| DC2
  N --> Q
  DC --> Q
  DC2 --> Q
```

| Flag in `revents` | On the listening fd | On a client fd |
|---|---|---|
| `POLLIN` | At least one connection is waiting. Call `accept()` once. | Bytes arrived, or the client closed. Call `recv()` once. |
| `POLLOUT` | Never requested. | The socket can take data. Call `send()` once, from `_outBuffer`. |
| `POLLHUP` | Socket broken: throw, the server stops. | Connection gone. Checked **after** `POLLIN` so final data is still read. |
| `POLLERR` / `POLLNVAL` | Socket broken: throw, the server stops. | Socket error or invalid fd. Disconnect at once. |

A client can be readable **and** writable in the same pass, so `POLLOUT` is
checked right after a successful read.

**Why the 1-second timeout?** If Ctrl-C arrives after the `while (g_running)` check
but just before `poll()` goes to sleep, it doesn't interrupt that `poll()`. The
timeout makes the loop check `g_running` again within a second.

### `recv()` return values

| Return | Meaning | Action |
|---|---|---|
| `> 0` | That many bytes arrived (maybe half a line, maybe three lines) | Add them to `_inBuffer`, then handle every complete line |
| `0` | The client will send nothing more | `closeAfterFlush()`: send what is queued, then disconnect |
| `-1` | Error (after `POLLIN`) | Disconnect. **Never** check `errno == EAGAIN` and retry |

### Reading: from bytes to commands

TCP is a stream of bytes, so one `recv()` can bring half a line or several lines.
`readFromClient()`:

1. calls `recv()` **once** (up to 512 bytes) and appends the bytes to `_inBuffer`;
2. takes out every complete line with `extractLine()`, which cuts at `\n` and drops
   a `\r` before it;
3. gives each line to `handleLine()`, which parses it and passes it to the
   `Dispatcher` to run the command;
4. keeps what is left (an unfinished line) for the next `recv()`.

If 512 bytes or more pile up without a `\n`, the client gets `417 Input line was
too long`, and the rest of that line is thrown away. The client stays connected.

### Writing: from replies to bytes

Command handlers never call `send()`. They call `sendToClient()`, which adds the
reply to `_outBuffer` and turns `POLLOUT` on for that client. When `poll()` reports
`POLLOUT`, `flushClient()`:

1. calls `send()` **once** with everything in `_outBuffer`;
2. removes only the bytes that `send()` accepted, which can be fewer;
3. turns `POLLOUT` off when the buffer is empty.

`POLLOUT` is only on while something is waiting. A socket is writable almost all
the time, so leaving it on would make `poll()` return at once, forever: a busy loop
at 100% CPU.

---

## 4. A client's life: connect to disconnect

```mermaid
sequenceDiagram
  participant C as nc client
  participant K as Kernel
  participant S as Server run()
  Note over S: sleeping in poll()
  C->>K: connect to port 6667
  K->>K: TCP handshake, queue in backlog
  K-->>S: poll returns: listen fd POLLIN
  S->>K: accept() → new fd 4
  S->>K: fcntl(4, F_SETFL, O_NONBLOCK)
  S->>S: _clients[4] = new Client(4, "127.0.0.1")
  S->>S: _pollFds.push_back({4, POLLIN})
  Note over S: back to poll()
  C->>K: "PING abc\r\n"
  K-->>S: poll returns: fd 4 POLLIN
  S->>K: recv(4) → 10 bytes
  S->>S: _inBuffer → extractLine → "PING abc" → Dispatcher
  S->>S: queue the PONG in _outBuffer, POLLOUT on
  K-->>S: poll returns: fd 4 POLLOUT
  S->>K: send(4), buffer empty, POLLOUT off
  K-->>C: ":ircserv PONG ircserv :abc"
  C->>K: Ctrl-C closes the connection (FIN)
  K-->>S: poll returns: fd 4 POLLIN
  S->>K: recv(4) → 0
  S->>S: leave all channels, other members get QUIT
  S->>S: delete Client, erase from map
  S->>K: close(4)
  S->>S: erase _pollFds entry
```

A closed connection shows up as **readable**: `POLLIN`, then `recv()` returns 0.
That is how the server tells "client left" apart from "client sent data".

### Two ways to close a client

| | `disconnectClient(i)` | `closeAfterFlush(i, reason)` |
|---|---|---|
| Used for | errors: `recv()` or `send()` returned -1, `POLLERR`, `POLLHUP` | the `QUIT` command, and `recv()` returned 0 |
| Queued replies | lost, nobody can receive them | sent first, then the socket is closed |

Both call `leaveAllChannels()` **before** the `Client` is deleted. It sends `QUIT`
to everyone who shares a channel, removes the client from its channels, and deletes
channels that become empty. Otherwise a channel would keep a pointer to a deleted
client.

---

## 5. The trap in the loop: why index, and no `++i` after erase

Say fd 5 (index 2) disconnects, and fd 6 behind it also has data waiting.
`erase()` shifts every later element one slot left.

```
before erase:   [0] fd 3   [1] fd 4   [2] fd 5   [3] fd 6
after erase:    [0] fd 3   [1] fd 4   [2] fd 6
```

- **Wrong (always `++i`):** fd 6 slides into slot 2, then `i` becomes 3.
  fd 6 is skipped in this pass and its data waits for the next `poll()`.
- **Right (stay on `i` after erase):** `i` stays 2, which now holds fd 6,
  so it is handled in the same pass.

The opposite case is `push_back()` in `acceptClient()`: it can **reallocate**
the vector, invalidating any `pollfd &` or iterator you were holding. An index
survives both, so the loop never keeps a reference across a call. New clients
are added at the end with `revents == 0`, so the current pass skips them.

---

## 6. Shutdown: how Ctrl-C becomes a clean exit

```mermaid
sequenceDiagram
  participant U as You
  participant K as Kernel
  participant H as handleStopSignal
  participant S as run()
  participant D as ~Server()
  Note over S: sleeping in poll()
  U->>K: Ctrl-C
  K->>H: deliver SIGINT
  H->>H: g_running = 0 (nothing else)
  K-->>S: poll returns -1, errno EINTR
  S->>S: continue → while (g_running) is false
  S->>S: print "Shutting down", return
  Note over S,D: main's try block ends, server goes out of scope
  D->>D: delete every channel
  D->>K: close + delete every client
  D->>K: close listening fd
```

- Without the handler, SIGINT kills the process on the spot and **no destructor runs**.
- The handler only sets a `volatile sig_atomic_t` flag: a signal can interrupt the
  program anywhere (even mid-`new` or mid-`map` update), and that is the only thing
  guaranteed safe to do there.
- `sa_flags = 0` (no `SA_RESTART`) makes `poll()` return -1 with `EINTR` instead of
  quietly going back to sleep. Reading `errno` here is fine: it is `poll()`, not socket I/O.
- `SIGPIPE` is ignored, so a `send()` to a dead client returns -1 instead of
  killing the server. (`MSG_NOSIGNAL` is Linux-only, so it isn't used.)

---

## 7. Rules the code follows (what evaluators check)

| Rule | How |
|---|---|
| One `poll()` for everything | The listening fd and every client fd are in the same set. No second wait anywhere. |
| I/O only after readiness | One `accept()` or `recv()` after `POLLIN`, one `send()` after `POLLOUT`, always for the fd that `poll()` reported. |
| Every fd non-blocking | Exactly `fcntl(fd, F_SETFL, O_NONBLOCK)` on the listening fd and each accepted fd. No other flags. |
| `errno` never drives I/O | `accept()` returning -1 just goes back to the loop. `recv()` and `send()` errors disconnect. In `Server.cpp`, `errno` is only read for messages and `poll()`'s `EINTR`. |
| Server owns every fd | Each fd is closed exactly once: in `disconnectClient()` or the destructor. `Server` and `Client` can't be copied. |
| Partial data handled | `_inBuffer` keeps unfinished lines, `_outBuffer` keeps unsent bytes. |
| No leaks on any exit | Errors, client disconnects and Ctrl-C all end with valgrind showing 3 std fds and no heap in use. |

---

## 8. Code map (`src/Server.cpp`)

| Function | Job |
|---|---|
| `installSignalHandlers()` | SIGINT/SIGTERM set `g_running = 0`; SIGPIPE ignored. |
| `initListeningSocket()` | The five socket calls, then puts the listening fd at `_pollFds[0]`. |
| `failListeningSocket()` | Saves `strerror(errno)`, closes the fd, throws. |
| `run()` | The loop: `poll`, then walk the set by index and dispatch on `revents`. |
| `acceptClient()` | One `accept()`: set non-blocking, `new Client`, add `pollfd`. |
| `readFromClient()` | One `recv()`, then handle every complete line. Returns false if the client was removed. |
| `handleLine()` | Parse one line and dispatch it; `417` if it's too long. |
| `sendToClient()` | Queue a reply and turn `POLLOUT` on. Handlers call this. |
| `setPollOut()` | Turn `POLLOUT` on or off for one client. |
| `flushClient()` | One `send()`; remove the bytes that were sent. Returns false if the client was removed. |
| `leaveAllChannels()` | Send `QUIT` to the other members, remove the client from every channel, delete empty channels. |
| `closeAfterFlush()` | Leave the channels, send what is queued, then disconnect. |
| `disconnectClient()` | Leave the channels, delete `Client`, erase from map, close fd, erase `pollfd`. |
| `~Server()` | Delete all channels, close and delete all remaining clients, then close the listening fd. |

---

## 9. Testing

```bash
make && ./ircserv 6667 pw
# in 2-3 other terminals:
nc -C localhost 6667
```

- Type `PING abc` in a client → it gets `:ircserv PONG ircserv :abc`
- Type `com`, Ctrl-D, `man`, Ctrl-D, `d`, Enter → one `421 ... COMMAND :Unknown command`
- Ctrl-C a client → `Client disconnected: fd N`, others keep working
- Ctrl-C the server with clients still connected → `Shutting down`, every `nc` exits

Leak check (use a regular terminal: VS Code's terminal leaks its own fds,
shown as `<inherited from parent>`):

```bash
valgrind --track-fds=yes --leak-check=full ./ircserv 6667 pw
```

Expected at the end: `FILE DESCRIPTORS: 3 open (3 std)` and
`All heap blocks were freed -- no leaks are possible`.

Automated tests: `make test` runs everything normally and then under valgrind.
`make test FAST=1` skips valgrind.

Useful commands:

| Command | Shows |
|---|---|
| `ss -ltnp \| grep 6667` | which process is listening on the port |
| `nc -C localhost 6667` | connect as a client (`-C` sends `\r\n` on Enter) |

---

## 10. Check yourself

<details>
<summary>Why does the listening socket never receive chat messages?</summary>

Its only job is to accept connections. Each `accept()` returns a new fd for that
client, and all of that client's data goes through its own fd.
</details>

<details>
<summary>A client closes its terminal. Which flag does poll() report, and what does recv() return?</summary>

`POLLIN` (sometimes with `POLLHUP`), and `recv()` returns 0. Zero bytes means the
peer closed the connection.
</details>

<details>
<summary>Several clients connect at once. Why is one accept() per poll() enough?</summary>

The others stay in the kernel's queue. The next `poll()` reports `POLLIN` on the
listening fd again at once, so each turn of the loop accepts one more client.
This way every `accept()` comes right after a `poll()` that said it was ready.
</details>

<details>
<summary>Why is POLLIN checked before POLLHUP?</summary>

A client can send its last data and close at the same moment. Reading first means
that data is processed; the following `recv()` then returns 0 and disconnects normally.
</details>

<details>
<summary>What would happen with ++i after disconnectClient(i)?</summary>

The element after the erased one shifts into slot `i` and gets skipped for this
pass. Its event waits until the next `poll()`.
</details>

<details>
<summary>Why can the signal handler only set a flag?</summary>

It can interrupt the program at any instruction, even halfway through a `std::map`
update or a `new`. Only writing a `volatile sig_atomic_t` is guaranteed safe there.
The real cleanup happens later, in normal code.
</details>

<details>
<summary>Why does each client need an input buffer?</summary>

TCP is a byte stream, not a message stream. In testing, one client's
`PRIVMSG #a :split` arrived as `PRIV` in one `recv()` and `MSG #a :split` in the
next. `_inBuffer` joins the pieces, and `extractLine()` cuts at `\n`.
</details>

<details>
<summary>Why does each client need an output buffer?</summary>

`send()` may accept only part of the data, for example when the client reads
slowly. The rest waits in `_outBuffer` until the next `POLLOUT`, so nothing is lost
and the other clients aren't blocked.
</details>

<details>
<summary>Why is POLLOUT not always on?</summary>

A socket is writable almost all the time, so `poll()` would return at once on every
turn with nothing to send: 100% CPU for nothing.
</details>
