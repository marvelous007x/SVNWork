// Build in the MSI payload directory from an x64 Native Tools prompt:
// cl /nologo /W4 /O2 /MT path\to\SVNWorkSetupFocus.cpp /link /SUBSYSTEM:WINDOWS user32.lib
#define UNICODE
#define _UNICODE
#include <windows.h>
#include <cwchar>

namespace {
struct SetupPage {
    DWORD processId;
    HWND window;
};

BOOL CALLBACK findSetupPage(HWND window, LPARAM context) {
    auto& page = *reinterpret_cast<SetupPage*>(context);
    DWORD processId = 0;
    GetWindowThreadProcessId(window, &processId);
    if (processId != page.processId || !IsWindowVisible(window) || !IsWindowEnabled(window))
        return TRUE;

    wchar_t windowClass[64] = {};
    wchar_t title[128] = {};
    GetClassNameW(window, windowClass, ARRAYSIZE(windowClass));
    GetWindowTextW(window, title, ARRAYSIZE(title));
    if (wcscmp(windowClass, L"MsiDialogCloseClass") || wcscmp(title, L"SVN Work Setup"))
        return TRUE;

    page.window = window;
    return FALSE;
}

bool isFileManager(HWND window) {
    wchar_t name[64] = {};
    GetClassNameW(window, name, ARRAYSIZE(name));
    return !wcscmp(name, L"CabinetWClass") || !wcscmp(name, L"ExploreWClass")
        || !wcscmp(name, L"Clover_WidgetWin_0");
}
}

int WINAPI wWinMain(HINSTANCE, HINSTANCE, PWSTR arguments, int) {
    wchar_t* end = nullptr;
    SetupPage page{wcstoul(arguments, &end, 10), nullptr};
    LASTINPUTINFO initialInput{sizeof(LASTINPUTINFO), 0};
    if (!page.processId || *end || !GetLastInputInfo(&initialInput))
        return 0;

    const ULONGLONG start = GetTickCount64();
    ULONGLONG pageShown = 0;
    while (GetTickCount64() - start < 2500) {
        LASTINPUTINFO input{sizeof(LASTINPUTINFO), 0};
        if (!GetLastInputInfo(&input) || input.dwTime != initialInput.dwTime)
            break;

        if (!page.window) {
            EnumWindows(findSetupPage, reinterpret_cast<LPARAM>(&page));
            if (page.window)
                pageShown = GetTickCount64();
        } else {
            const auto age = GetTickCount64() - pageShown;
            if (age > 600 || !IsWindowVisible(page.window) || !IsWindowEnabled(page.window))
                break;
            HWND foreground = GetForegroundWindow();
            if (foreground && foreground != page.window) {
                if (!isFileManager(foreground))
                    break;
                // Let the shell finish activating its folder after the MSI startup window closes.
                if (age >= 120) {
                    SetForegroundWindow(page.window);
                    break;
                }
            }
        }
        Sleep(15);
    }
    return 0;
}
