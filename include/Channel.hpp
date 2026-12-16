#ifndef CHANNEL_HPP
# define CHANNEL_HPP

# include <string>
# include <set>
# include <cstddef>

class Client;
class Server;

class Channel
{
    private:
        std::string         _name;
        std::string         _topic;
        std::string         _key;
        // Non-owning pointers to channel members; Server owns the clients.
        // Remove a client from all channels before Server deletes it.
        std::set<Client *>  _members;
        // Operators are non-owning pointers and must also be channel members.
        std::set<Client *>  _operators;
        // Non-owning pointers; invitations are removed when clients disconnect.
        std::set<Client *>  _invited;
        bool                _inviteOnly;
        bool                _topicRestricted;
        std::size_t         _userLimit;
        // Channels must not be copied: Server manages their identity and lifetime.
        Channel(const Channel &other);
        Channel &operator=(const Channel &other);

    public:
        // Stores the channel name; name validation is the caller's responsibility.
        explicit            Channel(const std::string &name);
        const std::string   &getName() const;

        // An empty topic means no topic is set.
        void                setTopic(const std::string &topic);
        const std::string   &getTopic() const;

        // Clients must belong to the Server that owns this channel.
        // Add/remove return true only when membership changes.
        // Removing a member also removes their operator status.
        bool                addMember(Client &client);
        bool                removeMember(Client &client);
        bool                hasMember(Client &client) const;
        bool                isEmpty() const;

        // Read-only view of members; pointers are owned by Server.
        const std::set<Client *>    &getMembers() const;

        // Operators must be members. Add/remove return true only when
        // operator status changes.
        bool                addOperator(Client &client);
        bool                removeOperator(Client &client);
        bool                isOperator(Client &client) const;

        // Invited clients must belong to the Server that owns this channel.
        // Add/remove return true only when the invitation set changes.
        bool                addInvitation(Client &client);
        bool                removeInvitation(Client &client);
        bool                isInvited(Client &client) const;

        // Store mode state; command handlers enforce permissions.
        void                setInviteOnly(bool enabled);
        bool                isInviteOnly() const;
        void                setTopicRestricted(bool enabled);
        bool                isTopicRestricted() const;

        // An empty key means the channel has no key.
        void                setKey(const std::string &key);
        const std::string   &getKey() const;

        // Zero disables the limit; JOIN is responsible for enforcing it.
        void                setUserLimit(std::size_t limit);
        std::size_t         getUserLimit() const;
        bool                isFull() const;

        // Queues a line without CRLF to every member except the sender.
        void                sendToOtherMembers(Server &server, const Client &sender, const std::string &line) const;
};

#endif
