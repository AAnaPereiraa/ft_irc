#include "ChannelHandler.hpp"
#include "Channel.hpp"
#include "Client.hpp"
#include "Command.hpp"
#include "Reply.hpp"
#include "Server.hpp"
#include <vector>
#include <stdexcept>
#include <ctime>
#include <new>

std::vector<std::string> ChannelHandler::splitCommaSeparated(const std::string &value)
{
    std::vector<std::string> items;
    std::string::size_type start = 0;

    while (true)
    {
        std::string::size_type comma = value.find(',', start);

        if (comma == std::string::npos)
        {
            items.push_back(value.substr(start));
            break;
        }

        items.push_back(value.substr(start, comma - start));
        start = comma + 1;
    }
    return (items);
}

bool ChannelHandler::hasChannelParameter(Server &server, Client &client, const Command &command, const std::string &serverName)
{
    const std::vector<std::string> &params = command.getParams();

    if (params.empty() || params[0].empty())
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "461", command.getName(), "Not enough parameters"));
        return (false);
    }
    return (true);
}

std::string ChannelHandler::clientPrefix(const Client &client)
{
    return (":" + client.getNickname() + "!" + client.getUsername() + "@" + client.getHostname());
}

bool ChannelHandler::isValidChannelString(const std::string &value)
{
    if (value.empty())
        return (false);

    for (std::string::size_type i = 0; i < value.size(); ++i)
    {
        unsigned char c = static_cast<unsigned char>(value[i]);

        if (c == '\0' || c == '\a' || c == '\r' || c == '\n' || c == ' ' || c == ',' || c == ':')
            return (false);
    }

    return (true);
}

bool ChannelHandler::isValidJoinTarget(const std::string &target)
{
    if (target.size() < 2 || target.size() > 50)
        return (false);

    char prefix = target[0];

    if (prefix != '#' && prefix != '&' && prefix != '+' && prefix != '!')
        return (false);

    std::string::size_type start = 1;

    if (prefix == '!' && target[1] == '!')
    {
        if (target.size() + 4 > 50)
            return (false);
        start = 2;
    }

    std::string::size_type colon = target.find(':', start);

    if (colon == std::string::npos)
        return (isValidChannelString(target.substr(start)));

    return (isValidChannelString(target.substr(start, colon - start)) && isValidChannelString(target.substr(colon + 1)));
}

void ChannelHandler::sendNames(Server &server, Client &client, const Channel &channel, const std::string &serverName)
{
    if (!channel.hasMember(client))
        throw std::logic_error("sendNames: client is not a channel member");

    const std::set<Client *> &members = channel.getMembers();
    const std::string params = "= " + channel.getName();
    const std::string base = Reply::numeric(serverName, client, "353", params, "");
    std::string line = base;
    std::vector<std::string> replies;

    for (std::set<Client *>::const_iterator it = members.begin(); it != members.end(); ++it)
    {
        const std::string &nick = (*it)->getNickname();

        if (nick.empty())
            throw std::logic_error("sendNames: member has no nickname");

        std::string entry = channel.isOperator(**it) ? "@" + nick : nick;

        if (base.size() + entry.size() > MAX_LINE_LEN - 2)
            throw std::length_error("sendNames: nickname does not fit");

        std::size_t separator = (line.size() == base.size()) ? 0 : 1;

        if (line.size() + separator + entry.size() > MAX_LINE_LEN - 2)
        {
            replies.push_back(line);
            line = base;
            separator = 0;
        }

        if (separator != 0)
            line += " ";
        line += entry;
    }

    replies.push_back(line);

    std::string end = Reply::numeric(serverName, client, "366", channel.getName(), "End of /NAMES list");

    if (end.size() > MAX_LINE_LEN - 2)
        throw std::length_error("sendNames: end reply does not fit");

    replies.push_back(end);

    for (std::size_t i = 0; i < replies.size(); ++i)
        server.sendToClient(client, replies[i]);
}

bool ChannelHandler::canJoin(Server &server, Client &client, const Channel &channel, const std::string &key, const std::string &serverName)
{
    if (channel.isFull())
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "471", channel.getName(), "Cannot join channel (+l)"));
        return (false);
    }

    if (channel.isInviteOnly() && !channel.isInvited(client))
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "473", channel.getName(), "Cannot join channel (+i)"));
        return (false);
    }

    if (!channel.getKey().empty() && channel.getKey() != key)
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "475", channel.getName(), "Cannot join channel (+k)"));
        return (false);
    }

    return (true);
}

bool ChannelHandler::handlePart(Server &server, Client &client, const Command &command, const std::string &serverName)
{
    if (!client.isRegistered())
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "451", "", "You have not registered"));
        return (false);
    }

    if (!hasChannelParameter(server, client, command, serverName))
        return (false);

    const std::vector<std::string> &params = command.getParams();
    const std::vector<std::string> targets = splitCommaSeparated(params[0]);
    bool parted = false;

    for (std::size_t i = 0; i < targets.size(); ++i)
    {
        Channel *channel = server.findChannelByName(targets[i]);

        if (channel == NULL)
        {
            std::string replyTarget = targets[i];
            bool safeTarget = !replyTarget.empty() && replyTarget.size() <= 50;

            if (safeTarget && replyTarget[0] == ':')
                safeTarget = false;

            for (std::size_t j = 0; safeTarget && j < replyTarget.size(); ++j)
            {
                unsigned char c = static_cast<unsigned char>(replyTarget[j]);
                if (c <= 32 || c == 127)
                    safeTarget = false;
            }

            if (!safeTarget)
                replyTarget = "*";

            server.sendToClient(client, Reply::numeric(serverName, client, "403", replyTarget, "No such channel"));
            continue;
        }

        if (!channel->hasMember(client))
        {
            server.sendToClient(client, Reply::numeric(serverName, client, "442", channel->getName(), "You're not on that channel"));
            continue;
        }

        const std::string &reason = params.size() > 1 ? params[1] : client.getNickname();

        partChannel(server, client, *channel, reason);
        parted = true;
    }

    return (parted);
}

void ChannelHandler::partChannel(Server &server, Client &client, Channel &channel,
                                 const std::string &reason)
{
    if (!channel.hasMember(client))
        throw std::logic_error("partChannel: client is not a member");

    const std::string channelName = channel.getName();
    std::string line = clientPrefix(client) + " PART " + channelName;
    std::string truncatedReason = reason;

    if (line.size() + 2 > MAX_LINE_LEN - 2)
        throw std::length_error("partChannel: PART prefix is too long");

    // Reserve two bytes for CRLF and two for the trailing-parameter separator.
    std::size_t maxReason = MAX_LINE_LEN - 2 - line.size() - 2;

    // RFC 2812 section 3.2.2 says PART requests are always granted.
    // Truncate the reason instead of returning an error and leaving
    // the client in the channel.
    if (truncatedReason.size() > maxReason)
        truncatedReason.resize(maxReason);

    line += " :" + truncatedReason;

    server.sendToClient(client, line);
    channel.sendToOtherMembers(server, client, line);

    channel.removeMember(client);
    server.removeEmptyChannel(channelName);
}

void ChannelHandler::partAll(Server &server, Client &client)
{
    const std::vector<Channel *> channels = server.getChannelsForClient(client);

    for (std::size_t i = 0; i < channels.size(); ++i)
        partChannel(server, client, *channels[i], client.getNickname());
}

std::string ChannelHandler::generateSafeChannelId()
{
    std::time_t now = std::time(0);

    if (now < 0)
        throw std::runtime_error("generateSafeChannelId: invalid current time");

    // 36^5 is the number of identifiers representable with five characters.
    unsigned long value = static_cast<unsigned long>(now % 60466176L);
    const std::string alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890";
    std::string identifier(5, 'A');

    for (std::size_t i = identifier.size(); i > 0; --i)
    {
        identifier[i - 1] = alphabet[value % 36];
        value /= 36;
    }

    return (identifier);
}

Channel *ChannelHandler::createSafeChannel(Server &server, const std::string &shortName)
{
    if (!isValidJoinTarget("!!" + shortName))
        throw std::invalid_argument("createSafeChannel: invalid short name");

    bool ambiguous = false;
    Channel *existing = server.findSafeChannelByShortName(shortName, ambiguous);

    if (existing != NULL || ambiguous)
        return (NULL);

    std::string name = "!" + generateSafeChannelId() + shortName;

    return (server.createChannel(name));
}

std::string ChannelHandler::buildJoinLine(const Client &client, const Channel &channel)
{
    if (!client.isRegistered())
        throw std::logic_error("buildJoinLine: client is not registered");

    std::string line = clientPrefix(client) + " JOIN " + channel.getName();

    if (line.size() > MAX_LINE_LEN - 2)
        throw std::length_error("buildJoinLine: JOIN line is too long");

    return (line);
}

bool ChannelHandler::addJoinMember(Channel &channel, Client &client, bool created)
{
    if (!client.isRegistered())
        throw std::logic_error("addJoinMember: client is not registered");

    const std::string &name = channel.getName();

    if (name.empty() || (name[0] != '#' && name[0] != '&' && name[0] != '+' && name[0] != '!'))
        throw std::logic_error("addJoinMember: invalid channel type");

    if (created && !channel.isEmpty())
        throw std::logic_error("addJoinMember: new channel is not empty");

    if (!channel.addMember(client))
        return (false);

    if (!created || name[0] == '+')
        return (true);

    bool assigned;

    try
    {
        if (name[0] == '!')
            assigned = channel.setCreator(client);
        else
            assigned = channel.addOperator(client);
    }
    catch (const std::bad_alloc &)
    {
        channel.removeMember(client);
        throw;
    }

    if (!assigned)
    {
        channel.removeMember(client);
        throw std::logic_error("addJoinMember: could not assign initial privilege");
    }

    return (true);
}

bool ChannelHandler::handleJoin(Server &server, Client &client, const Command &command, const std::string &serverName)
{
    // Only registered clients can join channels.
    if (!client.isRegistered())
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "451", "", "You have not registered"));
        return (false);
    }

    if (!hasChannelParameter(server, client, command, serverName))
        return (false);

    const std::vector<std::string> &params = command.getParams();

    // JOIN 0 makes the client leave all channels.
    if (params[0] == "0")
    {
        partAll(server, client);
        return (true);
    }

    // Split the channel list and its optional keys.
    const std::vector<std::string> targets = splitCommaSeparated(params[0]);
    std::vector<std::string> keys;

    if (params.size() > 1)
        keys = splitCommaSeparated(params[1]);

    bool joined = false;

    // Process each requested channel independently.
    for (std::size_t i = 0; i < targets.size(); ++i)
    {
        const std::string &target = targets[i];

        // Reject invalid channel names safely.
        if (!isValidJoinTarget(target))
        {
            std::string replyTarget = target;
            bool safeReplyTarget = !replyTarget.empty() && replyTarget.size() <= 50;

            if (safeReplyTarget && replyTarget[0] == ':')
                safeReplyTarget = false;

            for (std::size_t j = 0; safeReplyTarget && j < replyTarget.size(); ++j)
            {
                unsigned char c = static_cast<unsigned char>(replyTarget[j]);

                if (c <= 32 || c == 127)
                    safeReplyTarget = false;
            }

            if (!safeReplyTarget)
                replyTarget = "*";

            server.sendToClient(client, Reply::numeric(serverName, client, "476", replyTarget, "Bad Channel Mask"));
            continue;
        }

        // Find or create the requested channel.
        Channel *channel = NULL;
        bool created = false;
        bool safeAlias = target.size() >= 2 && target[0] == '!' && target[1] == '!';

        if (safeAlias)
        {
            const std::string shortName = target.substr(2);
            bool ambiguous = false;

            channel = server.findSafeChannelByShortName(shortName, ambiguous);

            if (channel == NULL && !ambiguous)
            {
                channel = createSafeChannel(server, shortName);
                created = channel != NULL;
            }
        }
        else
        {
            channel = server.findChannelByName(target);

            if (channel == NULL && target[0] != '!')
            {
                channel = server.createChannel(target);
                created = channel != NULL;
            }
        }

        if (channel == NULL)
        {
            server.sendToClient(client, Reply::numeric(serverName, client, "403", target, "No such channel"));
            continue;
        }

        // Skip members who have already joined and check access.
        if (channel->hasMember(client))
            continue;

        const std::string key = i < keys.size() ? keys[i] : std::string();

        if (!canJoin(server, client, *channel, key, serverName))
        {
            if (created)
                server.removeEmptyChannel(channel->getName());
            continue;
        }

        // Add the member and clean up a new channel if it fails.
        const std::string channelName = channel->getName();
        bool added = false;

        try
        {
            added = addJoinMember(*channel, client, created);
        }
        catch (const std::bad_alloc &)
        {
            if (created)
                server.removeEmptyChannel(channelName);
            throw;
        }
        catch (const std::logic_error &)
        {
            if (created)
                server.removeEmptyChannel(channelName);
            throw;
        }

        if (!added)
        {
            if (created)
                server.removeEmptyChannel(channelName);
            continue;
        }

        // Finish the join and send the channel state.
        if (channel->isInvited(client))
            channel->removeInvitation(client);

        const std::string joinLine = buildJoinLine(client, *channel);

        server.sendToClient(client, joinLine);
        channel->sendToOtherMembers(server, client, joinLine);

        if (!channel->getTopic().empty())
        {
            server.sendToClient(client, Reply::numeric(serverName, client, "332", channelName, channel->getTopic()));
        }

        sendNames(server, client, *channel, serverName);
        joined = true;
    }

    // Report whether the client joined any channel.
    return (joined);
}
