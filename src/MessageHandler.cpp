#include "MessageHandler.hpp"
#include "Command.hpp"
#include "Client.hpp"
#include "Server.hpp"
#include "Reply.hpp"
#include "Channel.hpp"
#include <stdexcept>
#include <string>
#include <vector>

static MessageHandler::Result validateMessage(const Command &command, const std::string &expectedCommand)
{
    if (command.getName() != expectedCommand)
        return (MessageHandler::MESSAGE_WRONG_COMMAND);

    const std::vector<std::string> &params = command.getParams();

    if (params.empty() || params[0].empty())
        return (MessageHandler::MESSAGE_MISSING_TARGET);

    if (params.size() == 1)
        return (MessageHandler::MESSAGE_MISSING_TEXT);

    if (params.size() > 2)
        return (MessageHandler::MESSAGE_INVALID_PARAMETER_COUNT);

    if (params[1].empty())
        return (MessageHandler::MESSAGE_MISSING_TEXT);

    return (MessageHandler::MESSAGE_VALID);
}

MessageHandler::Result MessageHandler::validatePrivmsg(const Command &command)
{
    return (validateMessage(command, "PRIVMSG"));
}

MessageHandler::Result MessageHandler::validateNotice(const Command &command)
{
    return (validateMessage(command, "NOTICE"));
}

static std::string formatLine(const Client &sender, const std::string &hostname, const std::string &verb, const std::string &target, const std::string &text)
{
    const std::string head = ":" + sender.getNickname() + "!" + sender.getUsername() + "@" + hostname + " " + verb + " " + target + " :";

    if (head.size() >= MAX_LINE_LEN - 2)
        return (head + text);
    return (head + text.substr(0, MAX_LINE_LEN - 2 - head.size()));
}

std::string MessageHandler::formatPrivmsg(const Client &sender, const std::string &hostname, const std::string &target, const std::string &text)
{
    return (formatLine(sender, hostname, "PRIVMSG", target, text));
}

bool MessageHandler::validatePrivmsgOrReply(Server &server, Client &sender, const Command &command, const std::string &serverName)
{
    Result result = validatePrivmsg(command);

    if (result == MESSAGE_VALID)
        return (true);

    if (result == MESSAGE_WRONG_COMMAND)
        throw std::logic_error("validatePrivmsgOrReply: expected PRIVMSG");

    if (result == MESSAGE_MISSING_TARGET)
        server.sendToClient(sender, Reply::numeric(serverName, sender, "411", "", "No recipient given (PRIVMSG)"));
    else if (result == MESSAGE_MISSING_TEXT)
        server.sendToClient(sender, Reply::numeric(serverName, sender, "412", "", "No text to send"));
    else
        server.sendToClient(sender, Reply::numeric(serverName, sender, "400", "PRIVMSG", "Too many parameters"));

    return (false);
}

void MessageHandler::deliverToNick(Server &server, Client &sender, const std::string &serverName, const std::string &hostname, const std::string &target, const std::string &text)
{
    Client *recipient = server.findClientByNick(target);

    if (recipient == NULL || !recipient->isRegistered())
    {
        std::string error = Reply::numeric(serverName, sender, "401", target, "No such nick/channel");

        if (error.size() > MAX_LINE_LEN - 2)
            error = Reply::numeric(serverName, sender, "401", "*", "No such nick/channel");

        server.sendToClient(sender, error);
        return;
    }

    std::string message = formatPrivmsg(sender, hostname, recipient->getNickname(), text);

    if (message.size() > MAX_LINE_LEN - 2)
    {
        server.sendToClient(sender, Reply::numeric(serverName, sender, "400", "PRIVMSG", "Message too long"));
        return;
    }

    server.sendToClient(*recipient, message);
}

static std::vector<std::string> splitTargets(const std::string &value)
{
    std::vector<std::string> targets;
    std::string::size_type start = 0;

    while (start <= value.size())
    {
        std::string::size_type comma = value.find(',', start);

        if (comma == std::string::npos)
            comma = value.size();
        if (comma > start)
            targets.push_back(value.substr(start, comma - start));
        start = comma + 1;
    }
    return (targets);
}

static bool isChannelTarget(const std::string &target)
{
    return (target[0] == '#' || target[0] == '&' || target[0] == '+' || target[0] == '!');
}

void MessageHandler::deliverToChannel(Server &server, Client &sender, const std::string &serverName, const std::string &target, const std::string &text)
{
    Channel *channel = server.findChannelByName(target);

    if (channel == NULL)
    {
        std::string error = Reply::numeric(serverName, sender, "403", target, "No such channel");

        if (error.size() > MAX_LINE_LEN - 2)
            error = Reply::numeric(serverName, sender, "403", "*", "No such channel");
        server.sendToClient(sender, error);
        return;
    }

    if (!channel->hasMember(sender))
    {
        server.sendToClient(sender, Reply::numeric(serverName, sender, "404", channel->getName(), "Cannot send to channel"));
        return;
    }

    std::string message = formatPrivmsg(sender, sender.getHostname(), channel->getName(), text);

    if (message.size() > MAX_LINE_LEN - 2)
    {
        server.sendToClient(sender, Reply::numeric(serverName, sender, "400", "PRIVMSG", "Message too long"));
        return;
    }

    channel->sendToOtherMembers(server, sender, message);
}

bool MessageHandler::handlePrivmsg(Server &server, Client &sender, const Command &command, const std::string &serverName)
{
    if (!validatePrivmsgOrReply(server, sender, command, serverName))
        return (false);

    const std::vector<std::string> &params = command.getParams();
    const std::vector<std::string> targets = splitTargets(params[0]);

    if (targets.empty())
    {
        server.sendToClient(sender, Reply::numeric(serverName, sender, "411", "", "No recipient given (PRIVMSG)"));
        return (false);
    }

    for (std::size_t i = 0; i < targets.size(); ++i)
    {
        if (isChannelTarget(targets[i]))
            deliverToChannel(server, sender, serverName, targets[i], params[1]);
        else
            deliverToNick(server, sender, serverName, sender.getHostname(), targets[i], params[1]);
    }
    return (true);
}

bool MessageHandler::handleNotice(Server &server, Client &sender, const Command &command, const std::string &serverName)
{
    (void)serverName;

    if (validateNotice(command) != MESSAGE_VALID)
        return (false);

    const std::vector<std::string> &params = command.getParams();
    const std::vector<std::string> targets = splitTargets(params[0]);

    for (std::size_t i = 0; i < targets.size(); ++i)
    {
        if (isChannelTarget(targets[i]))
        {
            Channel *channel = server.findChannelByName(targets[i]);

            if (channel == NULL || !channel->hasMember(sender))
                continue;

            const std::string line = formatLine(sender, sender.getHostname(), "NOTICE", channel->getName(), params[1]);

            if (line.size() <= MAX_LINE_LEN - 2)
                channel->sendToOtherMembers(server, sender, line);
        }
        else
        {
            Client *recipient = server.findClientByNick(targets[i]);

            if (recipient == NULL || !recipient->isRegistered())
                continue;

            const std::string line = formatLine(sender, sender.getHostname(), "NOTICE", recipient->getNickname(), params[1]);

            if (line.size() <= MAX_LINE_LEN - 2)
                server.sendToClient(*recipient, line);
        }
    }
    return (true);
}
