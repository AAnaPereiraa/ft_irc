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
#include <limits>
#include <sstream>
#include <iostream>

// RFC 2811, section 4.2.9 defines the channel user limit.
// Parse +l as a positive decimal value and reject overflow.
static bool parsePositiveLimit(const std::string &value, std::size_t &limit)
{
    if (value.empty())
        return (false);

    std::size_t parsed = 0;
    const std::size_t maxValue = std::numeric_limits<std::size_t>::max();

    for (std::string::size_type i = 0; i < value.size(); ++i)
    {
        unsigned char c = static_cast<unsigned char>(value[i]);

        if (c < '0' || c > '9')
            return (false);

        std::size_t digit = c - '0';

        if (parsed > (maxValue - digit) / 10)
            return (false);

        parsed = parsed * 10 + digit;
    }

    if (parsed == 0)
        return (false);

    limit = parsed;
    return (true);
}

// Builds RPL_CHANNELMODEIS (324); key and limit values are member-only.
static std::string buildModeQueryLine(Client &client, const Channel &channel, const std::string &serverName)
{
    std::string modes = "+";
    std::string parameters;

    if (channel.isInviteOnly())
        modes += "i";

    if (channel.isTopicRestricted())
        modes += "t";

    // RFC 2811, sections 4.2.9 and 4.2.10, restrict these values to members.
    if (channel.hasMember(client))
    {
        if (!channel.getKey().empty())
        {
            modes += "k";
            parameters += " " + channel.getKey();
        }

        if (channel.getUserLimit() != 0)
        {
            std::ostringstream limit;
            limit << channel.getUserLimit();
            modes += "l";
            parameters += " " + limit.str();
        }
    }

    return (":" + serverName + " 324 " + client.getNickname() + " " + channel.getName() + " " + modes + parameters);
}

static std::string safeReplyTarget(const std::string &target, std::size_t maxLen)
{
    if (target.empty() || target.size() > maxLen || target[0] == ':')
        return ("*");

    for (std::size_t i = 0; i < target.size(); ++i)
    {
        unsigned char c = static_cast<unsigned char>(target[i]);

        if (c <= 32 || c == 127)
            return ("*");
    }

    return (target);
}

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
            const std::string replyTarget = safeReplyTarget(targets[i], 50);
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
            const std::string replyTarget = safeReplyTarget(target, 50);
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

bool ChannelHandler::handleWho(Server &server, Client &client, const Command &command, const std::string &serverName)
{
    const std::vector<std::string> &params = command.getParams();

    if (params.empty() || params[0].empty())
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "461", "WHO", "Not enough parameters"));
        return (false);
    }

    const std::string &target = params[0];
    Channel *channel = server.findChannelByName(target);

    if (channel != NULL)
    {
        const bool operatorsOnly = params.size() > 1 && params[1] == "o";
        const std::set<Client *> &members = channel->getMembers();

        for (std::set<Client *>::const_iterator it = members.begin(); it != members.end(); ++it)
        {
            Client *member = *it;

            if (operatorsOnly && !channel->isOperator(*member))
                continue;

            std::string status = "H";
            if (channel->isOperator(*member))
                status += "@";

            std::string prefix =
                ":" + serverName + " 352 " + client.getNickname() + " " +
                channel->getName() + " " +
                member->getUsername() + " " +
                member->getHostname() + " " +
                serverName + " " +
                member->getNickname() + " " +
                status + " :0 ";

            const std::size_t maxContent = MAX_LINE_LEN - 2;
            if (prefix.size() > maxContent)
                continue;

            std::string realName = member->getRealName();
            const std::size_t available = maxContent - prefix.size();

            if (realName.size() > available)
                realName.resize(available);

            server.sendToClient(client, prefix + realName);
        }
    }

    server.sendToClient(client, Reply::numeric(serverName, client, "315", target, "End of /WHO list"));
    return (true);
}

// Handles channel MODE queries and changes for i, t, k, o and l.
bool ChannelHandler::handleMode(Server &server, Client &client, const Command &command, const std::string &serverName)
{
    if (!client.isRegistered())
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "451", "", "You have not registered"));
        return (false);
    }

    if (!hasChannelParameter(server, client, command, serverName))
        return (false);

    const std::vector<std::string> &params = command.getParams();
    if (server.findClientByNick(params[0]) == &client)
    {
        std::cerr << "MODE: user modes are not supported" << std::endl;
        return (false);
    }
    Channel *channel = server.findChannelByName(params[0]);

    if (channel == NULL)
    {
        const std::string replyTarget = safeReplyTarget(params[0], 50);
        server.sendToClient(client, Reply::numeric(serverName, client, "403", replyTarget, "No such channel"));
        return (false);
    }

    // MODE #channel with no mode string requests the current channel modes.
    if (params.size() == 1)
    {
        const std::string line = buildModeQueryLine(client, *channel, serverName);

        if (line.size() > MAX_LINE_LEN - 2)
        {
            const std::string error = Reply::numeric(
                serverName, client, "461", "MODE", "Mode query reply is too long");

            if (error.size() <= MAX_LINE_LEN - 2)
                server.sendToClient(client, error);
            else
                std::cerr << "handleMode: error reply is too long" << std::endl;
            return (false);
        }

        server.sendToClient(client, line);
        return (true);
    }

    // '+' channels do not support configurable channel modes.
    if (!channel->getName().empty() && channel->getName()[0] == '+')
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "477", channel->getName(), "Channel doesn't support modes"));
        return (false);
    }

    if (!channel->isOperator(client))
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "482", channel->getName(), "You're not channel operator"));
        return (false);
    }

    const std::string &modeSpec = params[1];

    if (modeSpec.empty())
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "461", "MODE", "Invalid mode string"));
        return (false);
    }

    /*
     * Validate the complete mode string and count its required arguments
     * before changing channel state, so missing parameters cannot cause
     * a partially applied command.
     */
    char sign = 0;
    bool hasModeLetter = false;
    std::size_t requiredParams = 0;
    std::size_t optionalKeyModes = 0;

    for (std::string::size_type i = 0; i < modeSpec.size(); ++i)
    {
        const char mode = modeSpec[i];

        if (mode == '+' || mode == '-')
        {
            sign = mode;
            continue;
        }

        if (sign == 0)
        {
            server.sendToClient(client, Reply::numeric(serverName, client, "461", "MODE", "Mode string must start with + or -"));
            return (false);
        }

        if (mode != 'i' && mode != 't' && mode != 'k' && mode != 'o' && mode != 'l')
        {
            server.sendToClient(client, Reply::numeric(serverName, client, "472", std::string(1, mode), "is unknown mode char to me"));
            return (false);
        }

        hasModeLetter = true;

        if (mode == 'o' || ((mode == 'k' || mode == 'l') && sign == '+'))
            ++requiredParams;
        else if (mode == 'k' && sign == '-')
            ++optionalKeyModes;
    }

    if (!hasModeLetter)
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "461", "MODE", "Mode string has no modes"));
        return (false);
    }

    if (requiredParams > 3)
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "461", "MODE", "Too many mode parameters"));
        return (false);
    }

    if (params.size() < 2 + requiredParams)
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "461", "MODE", "Not enough parameters"));
        return (false);
    }

    std::size_t optionalKeyParams = params.size() - 2 - requiredParams;
    if (optionalKeyParams > optionalKeyModes)
        optionalKeyParams = optionalKeyModes;

    if (requiredParams + optionalKeyParams > 3)
    {
        server.sendToClient(client, Reply::numeric(
            serverName, client, "461", "MODE", "Too many mode parameters"));
        return (false);
    }

    std::string changedModes;
    std::string changedParams;
    char lastOutputSign = 0;
    std::size_t paramIndex = 2;
    sign = 0;

    for (std::string::size_type i = 0; i < modeSpec.size(); ++i)
    {
        const char mode = modeSpec[i];

        if (mode == '+' || mode == '-')
        {
            sign = mode;
            continue;
        }

        const bool optionalKey = mode == 'k' && sign == '-';
        const bool takesParameter = mode == 'o' || ((mode == 'k' || mode == 'l') && sign == '+') || (optionalKey && optionalKeyParams > 0);
        std::string argument;

        if (takesParameter)
        {
            argument = params[paramIndex++];
            if (optionalKey)
                --optionalKeyParams;
        }
        else if (optionalKey)
            argument = channel->getKey();

        if (mode == 'k')
        {
            const std::size_t maxKeyLength = 23;
            bool validKey = (!argument.empty() || (optionalKey && !takesParameter)) && (sign != '+' || argument.size() <= maxKeyLength);

            for (std::string::size_type j = 0; validKey && j < argument.size(); ++j)
            {
                unsigned char c = static_cast<unsigned char>(argument[j]);
                if (c <= 32 || c == 127 || c == ',')
                    validKey = false;
            }

            if (!validKey)
            {
                server.sendToClient(client, Reply::numeric(serverName, client, "461", "MODE", "Invalid channel key"));
                continue;
            }

            if (sign == '+' && !channel->getKey().empty())
            {
                server.sendToClient(client, Reply::numeric(serverName, client, "467", channel->getName(), "Channel key already set"));
                continue;
            }
        }

        std::size_t newLimit = 0;

        if (mode == 'l' && sign == '+' && !parsePositiveLimit(argument, newLimit))
        {
            server.sendToClient(client, Reply::numeric(serverName, client, "461", "MODE", "Invalid user limit"));
            continue;
        }

        Client *targetClient = NULL;

        if (mode == 'o')
        {
            targetClient = server.findClientByNick(argument);

            if (targetClient == NULL || !channel->hasMember(*targetClient))
            {
                server.sendToClient(client, Reply::numeric(serverName, client, "441", argument + " " + channel->getName(), "They aren't on that channel"));
                continue;
            }
        }

        bool changed = false;

        if (mode == 'i')
            changed = channel->isInviteOnly() != (sign == '+');
        else if (mode == 't')
            changed = channel->isTopicRestricted() != (sign == '+');
        else if (mode == 'k')
            changed = sign == '+' || !channel->getKey().empty();
        else if (mode == 'o')
            changed = channel->isOperator(*targetClient) != (sign == '+');
        else if (mode == 'l')
            changed = sign == '+' ? channel->getUserLimit() != newLimit : channel->getUserLimit() != 0;

        if (!changed)
            continue;

        // Build and size-check the prospective broadcast before mutating state.
        std::string nextModes = changedModes;
        std::string nextParams = changedParams;
        char nextOutputSign = lastOutputSign;

        if (nextOutputSign != sign)
        {
            nextModes += sign;
            nextOutputSign = sign;
        }

        nextModes += mode;

        if (takesParameter || optionalKey)
            nextParams += " " + argument;

        const std::string line = clientPrefix(client) + " MODE " + channel->getName() + " " + nextModes + nextParams;

        if (line.size() > MAX_LINE_LEN - 2)
        {
            server.sendToClient(client, Reply::numeric(serverName, client, "461", "MODE", "Mode change is too long"));
            continue;
        }

        if (mode == 'i')
            channel->setInviteOnly(sign == '+');
        else if (mode == 't')
            channel->setTopicRestricted(sign == '+');
        else if (mode == 'k')
            channel->setKey(sign == '+' ? argument : std::string());
        else if (mode == 'o')
        {
            if (sign == '+')
                channel->addOperator(*targetClient);
            else
                channel->removeOperator(*targetClient);
        }
        else if (mode == 'l')
            channel->setUserLimit(sign == '+' ? newLimit : 0);

        changedModes = nextModes;
        changedParams = nextParams;
        lastOutputSign = nextOutputSign;
    }

    if (changedModes.empty())
        return (false);

    const std::string line = clientPrefix(client) + " MODE " + channel->getName() + " " + changedModes + changedParams;

    server.sendToClient(client, line);
    channel->sendToOtherMembers(server, client, line);
    return (true);
}

// Processes INVITE and stores the invitation for a later JOIN.
bool ChannelHandler::handleInvite(Server &server, Client &client, const Command &command, const std::string &serverName)
{
    if (!client.isRegistered())
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "451", "", "You have not registered"));
        return (false);
    }

    const std::vector<std::string> &params = command.getParams();

    if (params.size() < 2 || params[0].empty() || params[1].empty())
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "461", "INVITE", "Not enough parameters"));
        return (false);
    }

    const std::string &targetNick = params[0];
    const std::string &channelName = params[1];
    bool safeChannelParameter = !channelName.empty() && channelName[0] != ':';

    for (std::string::size_type i = 0; safeChannelParameter && i < channelName.size(); ++i)
    {
        unsigned char c = static_cast<unsigned char>(channelName[i]);
        if (c <= 32 || c == 127)
            safeChannelParameter = false;
    }

    if (!safeChannelParameter)
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "461", "INVITE", "Invalid channel parameter"));
        return (false);
    }

    if (!isValidJoinTarget(channelName))
    {
        const std::string replyTarget = safeReplyTarget(channelName, 50);
        server.sendToClient(client, Reply::numeric(
            serverName, client, "476", replyTarget, "Bad Channel Mask"));
        return (false);
    }

    Channel *channel = server.findChannelByName(channelName);

    if (channel != NULL)
    {
        if (!channel->hasMember(client))
        {
            server.sendToClient(client, Reply::numeric(serverName, client, "442", channel->getName(), "You're not on that channel"));
            return (false);
        }

        if (channel->isInviteOnly() && !channel->isOperator(client))
        {
            server.sendToClient(client, Reply::numeric(serverName, client, "482", channel->getName(), "You're not channel operator"));
            return (false);
        }
    }

    Client *target = server.findClientByNick(targetNick);

    if (target == NULL || !target->isRegistered())
    {
        std::string replyNick = targetNick;
        bool safeReplyNick = !replyNick.empty() && replyNick.size() <= 9;

        for (std::string::size_type i = 0; safeReplyNick && i < replyNick.size(); ++i)
        {
            unsigned char c = static_cast<unsigned char>(replyNick[i]);
            if (c < 33 || c > 126)
                safeReplyNick = false;
        }

        if (!safeReplyNick)
            replyNick = "*";

        server.sendToClient(client, Reply::numeric(serverName, client, "401", replyNick, "No such nick/channel"));
        return (false);
    }

    if (channel != NULL && channel->hasMember(*target))
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "443", target->getNickname() + " " + channel->getName(), "is already on channel"));
        return (false);
    }

    std::string inviteChannelName = channelName;
    if (channel != NULL)
        inviteChannelName = channel->getName();

    const std::string inviteLine = clientPrefix(client) + " INVITE " + target->getNickname() + " " + inviteChannelName;
    const std::string invitingReply = ":" + serverName + " 341 " + client.getNickname() + " " + target->getNickname() + " " + inviteChannelName;

    if (inviteLine.size() > MAX_LINE_LEN - 2 || invitingReply.size() > MAX_LINE_LEN - 2)
    {
        const std::string error = Reply::numeric(
            serverName, client, "461", "INVITE", "INVITE reply is too long");

        if (error.size() <= MAX_LINE_LEN - 2)
            server.sendToClient(client, error);
        else
            std::cerr << "handleInvite: error reply is too long" << std::endl;
        return (false);
    }

    if (channel != NULL)
        channel->addInvitation(*target);
    server.sendToClient(*target, inviteLine);
    server.sendToClient(client, invitingReply);
    return (true);
}

// Handles TOPIC queries and updates for a channel.
bool ChannelHandler::handleTopic(Server &server, Client &client, const Command &command, const std::string &serverName)
{
    if (!client.isRegistered())
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "451", "", "You have not registered"));
        return (false);
    }

    const std::vector<std::string> &params = command.getParams();

    if (params.empty() || params[0].empty())
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "461", "TOPIC", "Not enough parameters"));
        return (false);
    }

    if (params.size() > 2)
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "461", "TOPIC", "Too many parameters"));
        return (false);
    }

    const std::string &channelName = params[0];
    const bool validChannelTarget = isValidJoinTarget(channelName);
    Channel *channel = validChannelTarget ? server.findChannelByName(channelName) : NULL;

    if (channel == NULL)
    {
        const std::string replyChannel = validChannelTarget ? channelName : "*";
        server.sendToClient(client, Reply::numeric(serverName, client, "403", replyChannel, "No such channel"));
        return (false);
    }

    // Without a topic parameter, return the current topic or RPL_NOTOPIC.
    if (params.size() == 1)
    {
        if (channel->getTopic().empty())
        {
            server.sendToClient(client, Reply::numeric(serverName, client, "331", channel->getName(), "No topic is set"));
            return (true);
        }

        const std::string reply = Reply::numeric(serverName, client, "332", channel->getName(), channel->getTopic());

        if (reply.size() > MAX_LINE_LEN - 2)
        {
            server.sendToClient(client, Reply::numeric(serverName, client, "417", "", "Topic is too long to send"));
            return (false);
        }

        server.sendToClient(client, reply);
        return (true);
    }

    if (!channel->hasMember(client))
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "442", channel->getName(), "You're not on that channel"));
        return (false);
    }

    if (channel->isTopicRestricted() && !channel->isOperator(client))
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "482", channel->getName(), "You're not channel operator"));
        return (false);
    }

    const std::string &topic = params[1];
    const std::string topicLine = clientPrefix(client) + " TOPIC " + channel->getName() + " :" + topic;

    // Reserve room for the longest valid nickname in a later 332 reply.
    const std::string maxTopicReply = ":" + serverName + " 332 123456789 " + channel->getName() + " :" + topic;

    if (topicLine.size() > MAX_LINE_LEN - 2 || maxTopicReply.size() > MAX_LINE_LEN - 2)
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "417", "", "Topic is too long"));
        return (false);
    }

    channel->setTopic(topic);
    server.sendToClient(client, topicLine);
    channel->sendToOtherMembers(server, client, topicLine);
    return (true);
}

// Processes KICK requests and removes successfully kicked members.
bool ChannelHandler::handleKick(Server &server, Client &client, const Command &command, const std::string &serverName)
{
    if (!client.isRegistered())
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "451", "", "You have not registered"));
        return (false);
    }

    const std::vector<std::string> &params = command.getParams();

    if (params.size() < 2 || params[0].empty() || params[1].empty())
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "461", "KICK", "Not enough parameters"));
        return (false);
    }

    if (params.size() > 3)
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "461", "KICK", "Too many parameters"));
        return (false);
    }

    const std::vector<std::string> channels = splitCommaSeparated(params[0]);
    const std::vector<std::string> users = splitCommaSeparated(params[1]);

    // RFC 2812 section 3.2.8 allows one channel with many users,
    // or equal-length channel and user lists that are paired by index.
    if (channels.size() != 1 && channels.size() != users.size())
    {
        server.sendToClient(client, Reply::numeric(serverName, client, "461", "KICK", "Channel and user lists do not match"));
        return (false);
    }

    const std::string reason = params.size() > 2 ? params[2] : client.getNickname();
    bool kicked = false;

    for (std::size_t i = 0; i < users.size(); ++i)
    {
        const std::string &channelTarget = channels.size() == 1 ? channels[0] : channels[i];
        const std::string &userTarget = users[i];
        const std::string replyChannel = safeReplyTarget(channelTarget, 50);

        if (!isValidJoinTarget(channelTarget))
        {
            server.sendToClient(client, Reply::numeric(serverName, client, "476", replyChannel, "Bad Channel Mask"));
            continue;
        }

        Channel *channel = server.findChannelByName(channelTarget);

        if (channel == NULL)
        {
            server.sendToClient(client, Reply::numeric(serverName, client, "403", replyChannel, "No such channel"));
            continue;
        }

        if (!channel->hasMember(client))
        {
            server.sendToClient(client, Reply::numeric(serverName, client, "442", channel->getName(), "You're not on that channel"));
            continue;
        }

        if (!channel->isOperator(client))
        {
            server.sendToClient(client, Reply::numeric(serverName, client, "482", channel->getName(), "You're not channel operator"));
            continue;
        }

        Client *target = server.findClientByNick(userTarget);

        if (target == NULL || !channel->hasMember(*target))
        {
            std::string replyNick = userTarget;
            bool safeNick = !replyNick.empty() && replyNick.size() <= 9;

            for (std::string::size_type j = 0; safeNick && j < replyNick.size(); ++j)
            {
                unsigned char c = static_cast<unsigned char>(replyNick[j]);
                if (c < 33 || c > 126)
                    safeNick = false;
            }

            if (!safeNick)
                replyNick = "*";

            server.sendToClient(client, Reply::numeric(serverName, client, "441", replyNick + " " + channel->getName(), "They aren't on that channel"));
            continue;
        }

        const std::string channelName = channel->getName();
        std::string line = clientPrefix(client) + " KICK " + channelName + " " + target->getNickname();

        if (line.size() + 2 > MAX_LINE_LEN - 2)
            throw std::length_error("handleKick: KICK prefix is too long");

        // Truncate only the comment so the valid kick still takes effect.
        const std::size_t maxReason = MAX_LINE_LEN - 2 - line.size() - 2;
        std::string truncatedReason = reason;

        if (truncatedReason.size() > maxReason)
            truncatedReason.resize(maxReason);

        line += " :" + truncatedReason;

        // Notify the whole channel before removing the target.
        server.sendToClient(client, line);
        channel->sendToOtherMembers(server, client, line);

        channel->removeMember(*target);
        server.removeEmptyChannel(channelName);
        kicked = true;
    }

    return (kicked);
}