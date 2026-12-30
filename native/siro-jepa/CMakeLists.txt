cmake_minimum_required(VERSION 3.18)
project(siro-jepa LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

find_package(Torch REQUIRED)
find_package(JPEG REQUIRED)

set(JEPA_SOURCES
    src/dataset.cpp
    src/model.cpp
    src/sigreg.cpp
    src/train.cpp
)

add_library(siro_jepa STATIC ${JEPA_SOURCES})
target_include_directories(siro_jepa PUBLIC include ${JPEG_INCLUDE_DIR})
target_link_libraries(siro_jepa PUBLIC ${TORCH_LIBRARIES} JPEG::JPEG)
target_compile_options(siro_jepa PRIVATE ${TORCH_CXX_FLAGS})

add_executable(siro-jepa src/main.cpp)
target_link_libraries(siro-jepa PRIVATE siro_jepa)

add_executable(siro-jepa-test tests/test_jepa.cpp)
target_link_libraries(siro-jepa-test PRIVATE siro_jepa)

if(MSVC)
  file(GLOB TORCH_DLLS "${TORCH_INSTALL_PREFIX}/lib/*.dll")
  foreach(tgt siro-jepa siro-jepa-test)
    add_custom_command(TARGET ${tgt} POST_BUILD
      COMMAND ${CMAKE_COMMAND} -E copy_if_different ${TORCH_DLLS} $<TARGET_FILE_DIR:${tgt}>)
  endforeach()
endif()
