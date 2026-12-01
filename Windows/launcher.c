#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <wchar.h>

static const wchar_t *arguments(void)
{
    const wchar_t *command = GetCommandLineW();
    if (*command == L'"') {
        ++command;
        while (*command && *command != L'"')
            ++command;
        if (*command)
            ++command;
    } else {
        while (*command && *command != L' ' && *command != L'\t')
            ++command;
    }
    return command;
}

static int startup_error(void)
{
    MessageBoxW(NULL, L"听译字幕未能启动。请重新运行安装程序。",
        L"听译字幕", MB_OK | MB_ICONERROR);
    return 1;
}

int WINAPI wWinMain(HINSTANCE instance, HINSTANCE previous, PWSTR args, int show)
{
    static wchar_t directory[32768], python[32768], script[32768], command[32768];
    DWORD length = GetModuleFileNameW(NULL, directory, ARRAYSIZE(directory));
    if (length == 0 || length >= ARRAYSIZE(directory))
        return startup_error();
    wchar_t *name = wcsrchr(directory, L'\\');
    if (!name)
        return startup_error();
    *name = 0;
    if (swprintf(python, ARRAYSIZE(python), L"%ls\\runtime\\pythonw.exe", directory) < 0 ||
        swprintf(script, ARRAYSIZE(script), L"%ls\\app\\main.py", directory) < 0 ||
        swprintf(command, ARRAYSIZE(command), L"\"%ls\" -B \"%ls\"%ls", python, script, arguments()) < 0)
        return startup_error();
    STARTUPINFOW startup = { .cb = sizeof(STARTUPINFOW) };
    PROCESS_INFORMATION process = {0};
    if (!CreateProcessW(python, command, NULL, NULL, FALSE, 0, NULL, NULL, &startup, &process))
        return startup_error();
    CloseHandle(process.hThread);
    WaitForSingleObject(process.hProcess, INFINITE);
    DWORD status = 1;
    GetExitCodeProcess(process.hProcess, &status);
    CloseHandle(process.hProcess);
    return (int)status;
}
