cmake_minimum_required(VERSION 3.16)
project(doubao-voice LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

# 默认用系统装的 fcitx5-devel；没有 root 时可以指向解包出来的 devel rpm。
set(FCITX5_DEV_ROOT "" CACHE PATH "fcitx5-devel 前缀（留空则用 /usr）")
if(FCITX5_DEV_ROOT)
  set(_fcitx_inc "${FCITX5_DEV_ROOT}/include/Fcitx5")
  set(_fcitx_lib "${FCITX5_DEV_ROOT}/lib64")
else()
  set(_fcitx_inc "/usr/include/Fcitx5")
  set(_fcitx_lib "/usr/lib64")
endif()

if(NOT DEFINED VOXD_PATH)
  set(VOXD_PATH "/usr/local/lib/doubao-voice/voxd.py")
endif()

add_library(doubao-voice MODULE src/voiceaddon.cpp)

target_include_directories(doubao-voice PRIVATE "${_fcitx_inc}/Core" "${_fcitx_inc}/Utils" "${_fcitx_inc}/Config" "${_fcitx_inc}")
target_compile_definitions(doubao-voice PRIVATE VOXD_PATH="${VOXD_PATH}")
target_link_directories(doubao-voice PRIVATE "${_fcitx_lib}")
target_link_libraries(doubao-voice PRIVATE Fcitx5Core Fcitx5Utils)

install(TARGETS doubao-voice LIBRARY DESTINATION lib/fcitx5)
