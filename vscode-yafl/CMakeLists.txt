cmake_minimum_required(VERSION 3.19)
project(vscode-yafl NONE)

# Standalone project — NOT wired into the top-level YAFL build. It packages the
# VS Code language extension living in this directory.
#
#   cmake -S vscode-yafl -B vscode-yafl/build
#   cmake --build vscode-yafl/build --target install-extension
#
# install-extension installs the language client's npm dependencies (npm ci,
# from package-lock.json), then symlinks this source directory into the VS Code
# extensions directory, so edits are live after "Developer: Reload Window" with
# no rebuild.

# The source's package.json holds 0.0.0: a development copy. The extension
# carries YAFL's version (#228) only when it is packaged (package-vsix below,
# and the installer), which writes the version into a staged copy. The
# symlink install-extension makes is to the source itself, so it is
# yafl-0.0.0.
file(READ "${CMAKE_CURRENT_SOURCE_DIR}/package.json" _package)
string(JSON EXT_VERSION GET "${_package}" version)
set(EXT_ID "yafl-${EXT_VERSION}")

find_program(NPM_EXECUTABLE npm)

set(YAFL_VSCODE_EXTENSIONS_DIR "$ENV{HOME}/.vscode/extensions"
    CACHE PATH "Parent directory VS Code loads extensions from")

set(_link "${YAFL_VSCODE_EXTENSIONS_DIR}/${EXT_ID}")

# The language client needs its npm dependencies; without npm the extension
# still installs, with highlighting but no language server.
if(NPM_EXECUTABLE)
    set(_npm_ci COMMAND "${NPM_EXECUTABLE}" ci --no-fund --no-audit
                --prefix "${CMAKE_CURRENT_SOURCE_DIR}")
else()
    set(_npm_ci COMMAND "${CMAKE_COMMAND}" -E echo
                "npm not found: installing without the language client's dependencies")
endif()

add_custom_target(install-extension
    ${_npm_ci}
    COMMAND "${CMAKE_COMMAND}" -E make_directory "${YAFL_VSCODE_EXTENSIONS_DIR}"
    COMMAND "${CMAKE_COMMAND}" -E rm -rf "${_link}"
    COMMAND "${CMAKE_COMMAND}" -E create_symlink
            "${CMAKE_CURRENT_SOURCE_DIR}" "${_link}"
    COMMAND "${CMAKE_COMMAND}" -E echo
            "Linked ${_link} -> ${CMAKE_CURRENT_SOURCE_DIR}"
    COMMAND "${CMAKE_COMMAND}" -E echo
            "Run 'Developer: Reload Window' in VS Code to load it."
    VERBATIM)

add_custom_target(uninstall-extension
    COMMAND "${CMAKE_COMMAND}" -E rm -rf "${_link}"
    COMMAND "${CMAKE_COMMAND}" -E echo "Removed ${_link}"
    VERBATIM)

# package-vsix: build/yafl-<version>.vsix, the extension as the installer ships
# it, with YAFL's version written in and its dependencies included. The
# version is read from git by the runtime's version.cmake; stage_vscode.sh
# does the rest.
set(_repository "${CMAKE_CURRENT_SOURCE_DIR}/..")
add_custom_target(package-vsix
    COMMAND "${CMAKE_COMMAND}" -DSOURCE_DIR=${_repository}/yafllib
            -DOUTPUT_DIR=${CMAKE_CURRENT_BINARY_DIR}/version
            -P ${_repository}/yafllib/version.cmake
    COMMAND sh ${_repository}/packaging/stage_vscode.sh "${CMAKE_CURRENT_SOURCE_DIR}"
            "${CMAKE_CURRENT_BINARY_DIR}/version/yafl_version.txt" "${CMAKE_CURRENT_BINARY_DIR}"
    VERBATIM)
