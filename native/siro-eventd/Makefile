CXX ?= g++
CXXFLAGS ?= -std=c++17 -O2 -Wall -Wextra -Werror -pthread
LDFLAGS ?= -pthread -ljpeg

SRC := src/json.cpp src/log.cpp src/camera.cpp src/server.cpp src/main.cpp
OBJ := $(SRC:.cpp=.o)
BIN := build/siro-eventd
TEST_BIN := build/test_eventd

.PHONY: all test clean

all: $(BIN)

build:
	mkdir -p build

$(BIN): $(OBJ) | build
	$(CXX) $(CXXFLAGS) -o $@ $(OBJ) $(LDFLAGS)

src/%.o: src/%.cpp src/eventd.hpp
	$(CXX) $(CXXFLAGS) -Isrc -c -o $@ $<

$(TEST_BIN): tests/test_eventd.cpp src/json.cpp src/log.cpp src/camera.cpp src/eventd.hpp | build
	$(CXX) $(CXXFLAGS) -Isrc -o $@ tests/test_eventd.cpp src/json.cpp src/log.cpp src/camera.cpp $(LDFLAGS)

test: $(TEST_BIN)
	$(TEST_BIN)

clean:
	rm -rf build src/*.o
