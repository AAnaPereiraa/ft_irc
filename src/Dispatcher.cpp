#include "Dispatcher.hpp"
#include "Command.hpp"
#include "Registration.hpp"
#include "Client.hpp"
#include "Server.hpp"
#include "Reply.hpp"
#include "ChannelHandler.hpp"
#include "MessageHandler.hpp"
#include <exception>
#include <iostream>
#include <cctype>
#include <vector>

typedef bool (*CommandHandler)(Server &, Client &, const Command &, const std::string &);

struct CommandEntry
{
    const char      *name;
    CommandHandler  handler;
};

static bool handlePing(Server &server, Client &client, const Command &command, const std::string &serverName);
static bool handlePong(Server &server, Client &client, const Command &command, const std::string &serverName);
static bool handleQuit(Server &server, Client &client, const Command &command, const std::string &serverName);
static bool handleCap(Server &server, Client &client, const Command &command, const std::string &serverName);

static const CommandEntry commands[] = {
    {"PASS", Registration::handlePass},
    {"NICK", Registration::handleNick},
    {"USER", Registration::handleUser},
    {"WHO", ChannelHandler::handleWho},
    {"CAP", handleCap},
    {"PING", handlePing},
    {"PONG", handlePong},
    {"QUIT", handleQuit},
    {"NOTICE", MessageHandler::handleNotice},
    {"JOIN", ChannelHandler::handleJoin},
    {"PART", ChannelHandler::handlePart},
    {"PRIVMSG", MessageHandler::handlePrivmsg},
    {"KICK", ChannelHandler::handleKick},
    {"INVITE", ChannelHandler::handleInvite},
    {"TOPIC", ChannelHandler::handleTopic},
    {"MODE", ChannelHandler::handleMode}
};

static bool isLocalServer(const std::string &name, const std::string &serverName)
{
    if (name.size() != serverName.size())
        return (false);

    // Server names are compared without ASCII case sensitivity.
    for (std::size_t i = 0; i < name.size(); ++i)
    {
        if (std::tolower(static_cast<unsigned char>(name[i])) != std::tolower(static_cast<unsigned char>(serverName[i])))
            return (false);
    }
    return (true);
}

static void sendNoSuchServer(Server &server, Client &client, const std::string &name, const std::string &serverName)
{
    std::string target = name;

    // Keep invalid targets from breaking the numeric reply format.
    if (target.empty() || target[0] == ':')
        target = "*";

    for (std::size_t i = 0; i < target.size(); ++i)
    {
        unsigned char c = static_cast<unsigned char>(target[i]);

        if (c <= 32 || c >= 127)
            target = "*";
    }

    std::string reply = Reply::numeric(serverName, client, "402", target, "No such server");

    // A long target must not make the error itself exceed 512 bytes.
    if (reply.size() > MAX_LINE_LEN - 2)
        reply = Reply::numeric(serverName, client, "402", "*", "No such server");

    server.sendToClient(client, reply);
}

static bool validatePingPong(Server &server, Client &client, const Command &command, const std::string &serverName)
{
    const std::vector<std::string> &params = command.getParams();

    // RFC 2812, sections 3.7.2 and 3.7.3: PING and PONG may
    // return ERR_NOORIGIN (409) when the origin is missing.
    if (params.empty() || params[0].empty())
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "409", "", "No origin specified"));
        return (false);
    }

    if (params.size() > 2)
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "400", command.getName(), "Too many parameters"));
        return (false);
    }

    // RFC 2812 allows an optional destination server.
    // We only support the local server; unknown destinations get 402.
    if (params.size() == 2 && !isLocalServer(params[1], serverName))
    {
        sendNoSuchServer(server, client, params[1], serverName);
        return (false);
    }

    return (true);
}

static bool handlePing(Server &server, Client &client, const Command &command, const std::string &serverName)
{
    if (!validatePingPong(server, client, command, serverName))
        return (false);

    // RFC 2812: reply to PING with PONG.
    // Echoing the token also supports clients that use it to identify replies.
    const std::string line = ":" + serverName + " PONG " + serverName + " :" + command.getParams()[0];

    // RFC 2812, section 2.3: an IRC line must fit in 512 bytes,
    // including the CRLF appended later by queueMessage().
    // Do not truncate the token: the client must receive it unchanged.
    if (line.size() > MAX_LINE_LEN - 2)
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "400", "PING", "Response too long"));
        return (false);
    }

    server.sendToClient(client, line);
    return (true);
}

static bool handlePong(Server &server, Client &client,
    const Command &command, const std::string &serverName)
{
    // Server-initiated heartbeat is outside this project's scope.
    return (validatePingPong(server, client, command, serverName));
}

static bool handleQuit(Server &, Client &client, const Command &command, const std::string &)
{
    const std::vector<std::string> &params = command.getParams();

    // requestQuit uses the default reason when the string is empty.
    if (params.empty())
        client.requestQuit("");
    else
        client.requestQuit(params[0]);

    // The Server disconnects the client after dispatch returns.
    return (true);
}

static bool handleCap(Server &server, Client &client, const Command &command, const std::string &serverName)
{
    const std::vector<std::string> &params = command.getParams();

    if (params.empty())
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "410", "CAP", "Invalid CAP command"));
        return (false);
    }

    std::string subcommand = params[0];
    for (std::string::size_type i = 0; i < subcommand.size(); ++i)
        subcommand[i] = static_cast<char>(std::toupper(static_cast<unsigned char>(subcommand[i])));

    if (subcommand == "LS")
    {
        // This server currently offers no IRCv3 capabilities.
        server.sendToClient(client, ":" + serverName + " CAP * LS :");
        return (true);
    }

    if (subcommand == "LIST")
    {
        server.sendToClient(client, ":" + serverName + " CAP * LIST :");
        return (true);
    }

    if (subcommand == "REQ")
    {
        if (params.size() < 2)
        {
            server.sendToClient(client, Reply::numeric(serverName, client, "410", "REQ", "Invalid CAP command"));
            return (false);
        }

        server.sendToClient(client, ":" + serverName + " CAP * NAK :" + params[1]);
        return (true);
    }

    if (subcommand == "END")
        return (true);

    server.sendToClient(client, Reply::numeric(serverName, client, "410", subcommand, "Invalid CAP command"));
    return (false);
}

static const CommandEntry *findCommand(const std::string &name)
{
    for (std::size_t i = 0; i < sizeof(commands) / sizeof(commands[0]); ++i)
    {
        if (name == commands[i].name)
            return (&commands[i]);
    }
    return (0);
}

static bool isKnownCommand(const std::string &name)
{
    return (findCommand(name) != 0);
}

bool Dispatcher::dispatchHandler(Server &server, Client &client, const Command &command, const std::string &serverName, bool &accepted)
{
    accepted = false;

    const CommandEntry *entry = findCommand(command.getName());

    if (entry == 0 || entry->handler == 0)
        return (false);

    accepted = entry->handler(server, client, command, serverName);
    return (true);
}

bool Dispatcher::rejectBeforeRegistration(Server &server, Client &client, const Command &command, const std::string &serverName)
{
    const std::string &name = command.getName();

    if (client.isRegistered() || !isKnownCommand(name))
        return (false);

    if (name == "NOTICE")
        return (true);

    if (name == "PASS" || name == "NICK" || name == "USER" || name == "CAP" || name == "PING" || name == "PONG" || name == "QUIT")
        return (false);

    server.sendToClient(client, Reply::numeric(serverName, client, "451", "", "You have not registered"));
    return (true);
}

bool Dispatcher::dispatch(Server &server, Client &client, const Command &command, const std::string &serverName, const std::string &version, const std::string &creationDate, bool &accepted)
{
    try
    {
        accepted = false;

        if (rejectBeforeRegistration(server, client, command, serverName))
            return (true);

        if (!dispatchHandler(server, client, command, serverName, accepted))
        {
            if (command.getName() == "NOTICE")
                return (true);

            if (isKnownCommand(command.getName()))
                return (false);

            std::string reply = Reply::numeric(serverName, client, "421", command.getName(), "Unknown command");

            // A very long command name may not fit in the numeric reply.
            if (reply.size() > MAX_LINE_LEN - 2)
                reply = Reply::numeric(serverName, client, "421", "*", "Unknown command");

            server.sendToClient(client, reply);
            return (true);
        }

        if (accepted && !client.isRegistered() && client.hasNickname() && client.hasAcceptedPassword() && client.hasUserInfo())
        {
            const std::string nickname = client.getNickname();
            Client *owner = server.findClientByNick(nickname, &client);

            if (owner != NULL)
            {
                client.setNickname("");
                server.sendToClient(client, Reply::numeric(serverName, client, "433", nickname, "Nickname is already in use"));
                return (true);
            }
        }

        if (accepted && client.tryCompleteRegistration())
        {
            server.sendToClient(client, Reply::welcome(serverName, client, client.getHostname()));
            server.sendToClient(client, Reply::yourHost(serverName, client, version));
            server.sendToClient(client, Reply::created(serverName, client, creationDate));
            server.sendToClient(client, Reply::myInfo(serverName, client, version));
        }

        return (true);
    }
    catch (const std::exception &e)
    {
        accepted = false;
        std::cerr << "Dispatcher: command " << command.getName() << " failed: " << e.what() << std::endl;
        return (true);
    }
}
