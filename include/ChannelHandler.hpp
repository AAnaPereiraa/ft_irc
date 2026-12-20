#ifndef CHANNELHANDLER_HPP
# define CHANNELHANDLER_HPP

# include <string>
# include <vector>

class Client;
class Command;
class Server;
class Channel;

class ChannelHandler
{
    private:
        static std::vector<std::string> splitCommaSeparated(const std::string &value);
        static bool                     hasChannelParameter(Server &server, Client &client, const Command &command, const std::string &serverName);
        static std::string              clientPrefix(const Client &client);
        static bool                     isValidChannelString(const std::string &value);
        // Validates JOIN target syntax; JOIN 0 is handled separately.
        static bool                     isValidJoinTarget(const std::string &target);
        // Queues the channel's NAMES replies for a member.
        // Throws if a reply cannot fit in an IRC line.
        static void                     sendNames(Server &server, Client &client, const Channel &channel, const std::string &serverName);
        // Checks channel limit, invitation and key; queues an error on failure.
        // Call only when the client is not already a member.
        static bool                     canJoin(Server &server, Client &client, const Channel &channel, const std::string &key, const std::string &serverName);
        // Sends PART and removes a client from one channel.
        // The client must be a member; the channel may be deleted.
        static void                     partChannel(Server &server, Client &client, Channel &channel, const std::string &reason);
        // Parts all channels currently joined by the client.
        static void                     partAll(Server &server, Client &client);
        // RFC 2811, section 5.2.1: Generates a five-character safe-channel identifier from the current time.
        // Throws if the current time cannot be used.
        static std::string              generateSafeChannelId();
        // Creates an empty safe channel from a validated short name.
        // Returns NULL if the short name or generated full name is already in use.
        // The caller must add the creator or remove the empty channel on failure.
        static Channel                  *createSafeChannel(Server &server, const std::string &shortName);
        // Builds a JOIN line without CRLF for a registered client.
        // Throws if the client is unregistered or the line is too long.
        static std::string              buildJoinLine(const Client &client, const Channel &channel);
        // Adds a registered client and assigns initial privileges when created is true.
        // created means the channel was just created and must be empty.
        // Returns false if the client is already a member; access must be checked first.
        static bool addJoinMember(Channel &channel, Client &client, bool created);

    public:
        static bool handleJoin(Server &server, Client &client, const Command &command, const std::string &serverName);

        // Processes PART for each requested channel.
        // Returns true if the client leaves at least one channel.
        static bool handlePart(Server &server, Client &client, const Command &command, const std::string &serverName);

        // Handles channel mode queries and changes for i, t, k, o and l.
        // Returns true if a query is answered or at least one change succeeds.
        static bool handleMode(Server &server, Client &client, const Command &command, const std::string &serverName);

        // Invites a user to a channel and records the invitation for JOIN.
        static bool handleInvite(Server &server, Client &client, const Command &command, const std::string &serverName);

        // Handles TOPIC queries and updates.
        static bool handleTopic(Server &server, Client &client, const Command &command, const std::string &serverName);

        // Kicks one or more users from their channel or channels.
        static bool handleKick(Server &server, Client &client, const Command &command, const std::string &serverName);

        // Replies with RPL_WHOREPLY (352) and RPL_ENDOFWHO (315).
        static bool handleWho(Server &server, Client &client, const Command &command, const std::string &serverName);
};

#endif
