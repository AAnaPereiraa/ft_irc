#include "Channel.hpp"
#include "Server.hpp"

Channel::Channel(const std::string &name)
    : _name(name), _inviteOnly(false), _topicRestricted(!name.empty() && name[0] == '+'), _userLimit(0), _creator(NULL), _creatorAssigned(false)
{}

const std::string &Channel::getName() const
{
    return (_name);
}

bool Channel::addMember(Client &client)
{
    return (_members.insert(&client).second);
}

bool Channel::hasMember(Client &client) const
{
    return (_members.find(&client) != _members.end());
}

bool Channel::isEmpty() const
{
    return (_members.empty());
}

bool Channel::removeMember(Client &client)
{
    if (_creator == &client)
        _creator = NULL;

    _operators.erase(&client);
    return (_members.erase(&client) != 0);
}

bool Channel::addOperator(Client &client)
{
    if ((!_name.empty() && _name[0] == '+') || !hasMember(client))
        return (false);

    return (_operators.insert(&client).second);
}

bool Channel::removeOperator(Client &client)
{
    return (_operators.erase(&client) != 0);
}

bool Channel::isOperator(Client &client) const
{
    return (_operators.find(&client) != _operators.end());
}

void Channel::sendToOtherMembers(Server &server, const Client &sender, const std::string &line) const
{
    for (std::set<Client *>::const_iterator it = _members.begin();
         it != _members.end(); ++it)
    {
        if (*it != &sender)
            server.sendToClient(**it, line);
    }
}

void Channel::setTopic(const std::string &topic)
{
    _topic = topic;
}

const std::string &Channel::getTopic() const
{
    return (_topic);
}

bool Channel::addInvitation(Client &client)
{
    return (_invited.insert(&client).second);
}

bool Channel::removeInvitation(Client &client)
{
    return (_invited.erase(&client) != 0);
}

bool Channel::isInvited(Client &client) const
{
    return (_invited.find(&client) != _invited.end());
}

void Channel::setInviteOnly(bool enabled)
{
    _inviteOnly = enabled;
}

bool Channel::isInviteOnly() const
{
    return (_inviteOnly);
}

void Channel::setTopicRestricted(bool enabled)
{
    _topicRestricted = enabled;
}

bool Channel::isTopicRestricted() const
{
    return (_topicRestricted);
}

void Channel::setKey(const std::string &key)
{
    _key = key;
}

const std::string &Channel::getKey() const
{
    return (_key);
}

void Channel::setUserLimit(std::size_t limit)
{
    _userLimit = limit;
}

std::size_t Channel::getUserLimit() const
{
    return (_userLimit);
}

bool Channel::isFull() const
{
    return (_userLimit != 0 && _members.size() >= _userLimit);
}

const std::set<Client *> &Channel::getMembers() const
{
    return (_members);
}

bool Channel::setCreator(Client &client)
{
    if (_name.empty() || _name[0] != '!' || _creatorAssigned || _members.size() != 1 || !hasMember(client))
        return (false);

    if (!isOperator(client) && !addOperator(client))
        return (false);

    _creator = &client;
    _creatorAssigned = true;
    return (true);
}

bool Channel::isCreator(const Client &client) const
{
    return (_creator == &client);
}
