cmake_minimum_required(VERSION 3.18)
project(siro-jepa LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

find_package(JPEG REQUIRED)

option(SIRO_JEPA_CUDA "Optional CUDA + cuBLAS GEMM path" OFF)

set(JEPA_SOURCES
    src/nn.cpp
    src/dataset.cpp
    src/model.cpp
    src/train.cpp
)

add_library(siro_jepa STATIC ${JEPA_SOURCES})
target_include_directories(siro_jepa PUBLIC include ${JPEG_INCLUDE_DIR})
target_link_libraries(siro_jepa PUBLIC JPEG::JPEG)

if(MSVC)
  target_compile_options(siro_jepa PRIVATE /O2 /arch:AVX2)
else()
  target_compile_options(siro_jepa PRIVATE -O3 -mavx2 -mfma)
endif()

if(SIRO_JEPA_CUDA)
  enable_language(CUDA)
  find_package(CUDAToolkit REQUIRED)
  target_sources(siro_jepa PRIVATE src/cuda_gemm.cu)
  target_link_libraries(siro_jepa PUBLIC CUDA::cublas)
  target_compile_definitions(siro_jepa PUBLIC SIRO_JEPA_CUDA=1)
endif()

add_executable(siro-jepa src/main.cpp)
target_link_libraries(siro-jepa PRIVATE siro_jepa)

add_executable(siro-jepa-test tests/test_jepa.cpp)
target_link_libraries(siro-jepa-test PRIVATE siro_jepa)
