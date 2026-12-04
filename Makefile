NAME = ircserv
CXX = c++
CXXFLAGS = -Wall -Wextra -Werror -std=c++98

SRC_DIR = src
OBJ_DIR = obj

SRCS = $(SRC_DIR)/main.cpp \
       $(SRC_DIR)/Server.cpp \
       $(SRC_DIR)/Client.cpp \
       $(SRC_DIR)/Channel.cpp \
       $(SRC_DIR)/Command.cpp \
	$(SRC_DIR)/Registration.cpp \
       $(SRC_DIR)/Reply.cpp \
       $(SRC_DIR)/Dispatcher.cpp \
       $(SRC_DIR)/MessageHandler.cpp \
       $(SRC_DIR)/ChannelHandler.cpp
OBJS = $(SRCS:$(SRC_DIR)/%.cpp=$(OBJ_DIR)/%.o)
DEPS = $(OBJS:.o=.d)

all: $(NAME)

$(NAME): $(OBJS)
	$(CXX) $(CXXFLAGS) $(OBJS) -o $@

$(OBJ_DIR)/%.o: $(SRC_DIR)/%.cpp
	@mkdir -p $(OBJ_DIR)
	$(CXX) $(CXXFLAGS) -MMD -MP -Iinclude -c $< -o $@

clean:
	rm -rf $(OBJ_DIR)

fclean: clean
	rm -f $(NAME)

re: fclean all

# Integration tests (tests/test_server.py), also run by GitHub Actions.
# Integration tests: a normal pass, then a pass with the server under
# valgrind (fails on leaks, memory errors or sockets left open).
#   make test FULL=1   also print every valgrind report
#   make test FAST=1   skip the valgrind pass
test: $(NAME)
	@python3 tests/test_server.py $(if $(FULL),--full-report) $(if $(FAST),--no-valgrind)

-include $(DEPS)

.PHONY: all clean fclean re test