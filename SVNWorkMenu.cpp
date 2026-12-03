// Build from an x64 Native Tools prompt with MSVC and ATL:
// cl /EHsc /std:c++17 /O2 /MT /LD /D_WINDLL /utf-8 SVNWorkMenu.cpp /link /EXPORT:DllCanUnloadNow /EXPORT:DllGetClassObject shell32.lib ole32.lib user32.lib advapi32.lib
#include <atlbase.h>
#include <atlcom.h>
#include <shlobj.h>
#include <filesystem>
#include <memory>
#include <strsafe.h>

namespace fs = std::filesystem;

fs::path commitTarget(IShellItem* item) {
    PWSTR raw = nullptr;
    if (FAILED(item->GetDisplayName(SIGDN_FILESYSPATH, &raw)))
        return {};
    std::unique_ptr<wchar_t, decltype(&CoTaskMemFree)> name(raw, CoTaskMemFree);
    fs::path target(name.get());
    for (const auto& part : target) {
        if (_wcsicmp(part.c_str(), L".svn") == 0 || _wcsicmp(part.c_str(), L"_svn") == 0)
            return {};
    }
    DWORD attr = GetFileAttributesW(target.c_str());
    if (attr == INVALID_FILE_ATTRIBUTES)
        return {};
    fs::path dir = (attr & FILE_ATTRIBUTE_DIRECTORY) ? target : target.parent_path();
    for (; !dir.empty(); dir = dir.parent_path()) {
        DWORD marker = GetFileAttributesW((dir / L".svn" / L"wc.db").c_str());
        if (marker != INVALID_FILE_ATTRIBUTES && !(marker & FILE_ATTRIBUTE_DIRECTORY))
            return target;
        if (dir == dir.root_path())
            break;
    }
    return {};
}

bool isVersioned(const fs::path& target) {
    wchar_t proc[32768];
    DWORD size = sizeof(proc);
    if (RegGetValueW(HKEY_LOCAL_MACHINE, L"Software\\TortoiseSVN", L"ProcPath",
                     RRF_RT_REG_SZ | RRF_RT_REG_EXPAND_SZ | RRF_SUBKEY_WOW6464KEY,
                     nullptr, proc, &size) != ERROR_SUCCESS)
        return false;
    const auto bin = fs::path(proc).parent_path();
    const auto svn = bin / L"svn.exe";
    if (!svn.is_absolute())
        return false;

    // The working-copy query is local and depth-empty, including for directories.
    auto command = L"\"" + svn.wstring() + L"\" info --non-interactive --depth empty -- \"" +
                   target.wstring() + L"@\"";
    STARTUPINFOW startup{sizeof(startup)};
    PROCESS_INFORMATION process{};
    if (!CreateProcessW(svn.c_str(), command.data(), nullptr, nullptr, FALSE, CREATE_NO_WINDOW,
                        nullptr, bin.c_str(), &startup, &process))
        return false;
    CloseHandle(process.hThread);
    DWORD exitCode = 1;
    if (WaitForSingleObject(process.hProcess, 750) == WAIT_OBJECT_0)
        GetExitCodeProcess(process.hProcess, &exitCode);
    else
        TerminateProcess(process.hProcess, 1);
    CloseHandle(process.hProcess);
    return exitCode == 0;
}

class ShellModule : public ATL::CAtlDllModuleT<ShellModule> {};
ShellModule shellModule;

constexpr char verb[] = "SVNWorkLocalIgnore";
constexpr wchar_t wideVerb[] = L"SVNWorkLocalIgnore";

UINT commitMenuPosition(HMENU menu, UINT fallback) {
    const int count = GetMenuItemCount(menu);
    for (int position = 0; position < count; ++position) {
        wchar_t title[64]{};
        MENUITEMINFOW item{sizeof(item)};
        item.fMask = MIIM_SUBMENU | MIIM_STRING;
        item.dwTypeData = title;
        item.cch = ARRAYSIZE(title);
        if (GetMenuItemInfoW(menu, position, TRUE, &item) && item.hSubMenu &&
            (lstrcmpiW(title, L"TortoiseSVN") == 0 || lstrcmpiW(title, L"&TortoiseSVN") == 0))
            return position + 1;
    }
    return fallback;
}

class ATL_NO_VTABLE __declspec(uuid("A56D00C8-6AB2-479A-B4DE-735E6192E734")) SVNWorkMenu :
    public ATL::CComObjectRootEx<ATL::CComSingleThreadModel>,
    public ATL::CComCoClass<SVNWorkMenu, &__uuidof(SVNWorkMenu)>,
    public IShellExtInit, public IContextMenu {
    fs::path target;
public:
    DECLARE_NO_REGISTRY()
    DECLARE_NOT_AGGREGATABLE(SVNWorkMenu)
    BEGIN_COM_MAP(SVNWorkMenu)
        COM_INTERFACE_ENTRY(IShellExtInit)
        COM_INTERFACE_ENTRY(IContextMenu)
    END_COM_MAP()
    STDMETHOD(Initialize)(PCIDLIST_ABSOLUTE folder, IDataObject* data, HKEY) override try {
        target.clear();
        ATL::CComPtr<IShellItem> item;
        if (data) {
            ATL::CComPtr<IShellItemArray> items;
            HRESULT hr = SHCreateShellItemArrayFromDataObject(data, IID_PPV_ARGS(&items));
            if (FAILED(hr)) return hr;
            DWORD count = 0;
            if (FAILED(items->GetCount(&count)) || count != 1) return S_OK;
            hr = items->GetItemAt(0, &item);
            if (FAILED(hr)) return hr;
        } else if (folder) {
            HRESULT hr = SHCreateItemFromIDList(folder, IID_PPV_ARGS(&item));
            if (FAILED(hr)) return hr;
        }
        if (item) target = commitTarget(item);
        return S_OK;
    } catch (...) { return E_FAIL; }

    STDMETHOD(QueryContextMenu)(HMENU menu, UINT index, UINT first, UINT last, UINT flags) override try {
        if (target.empty() || first > last || (flags & (CMF_DEFAULTONLY | CMF_NOVERBS)))
            return S_OK;
        if (!isVersioned(target))
            return S_OK;
        if (!InsertMenuW(menu, commitMenuPosition(menu, index), MF_BYPOSITION | MF_STRING,
                         first, L"SVN-Commit..."))
            return E_FAIL;
        return MAKE_HRESULT(SEVERITY_SUCCESS, 0, 1);
    } catch (...) { return E_FAIL; }

    STDMETHOD(GetCommandString)(UINT_PTR id, UINT flags, UINT*, LPSTR out, UINT length) override {
        if (id != 0) return E_INVALIDARG;
        if (flags == GCS_VERBW) return StringCchCopyW(reinterpret_cast<LPWSTR>(out), length, wideVerb);
        if (flags == GCS_VERBA) return StringCchCopyA(out, length, verb);
        if (flags == GCS_VALIDATEW || flags == GCS_VALIDATEA) return S_OK;
        return E_NOTIMPL;
    }

    STDMETHOD(InvokeCommand)(LPCMINVOKECOMMANDINFO info) override try {
        if (!info || target.empty()) return E_INVALIDARG;
        auto ex = reinterpret_cast<const CMINVOKECOMMANDINFOEX*>(info);
        if (info->cbSize >= sizeof(*ex) && (info->fMask & CMIC_MASK_UNICODE) && !IS_INTRESOURCE(ex->lpVerbW)) {
            if (_wcsicmp(ex->lpVerbW, wideVerb)) return E_INVALIDARG;
        } else if (IS_INTRESOURCE(info->lpVerb)) {
            if (info->lpVerb != MAKEINTRESOURCEA(0)) return E_INVALIDARG;
        } else {
            if (_stricmp(info->lpVerb, verb)) return E_INVALIDARG;
        }
        if (!isVersioned(target)) return E_INVALIDARG;
        std::wstring module(32768, L'\0');
        DWORD n = GetModuleFileNameW(ATL::_AtlBaseModule.GetModuleInstance(), module.data(), static_cast<DWORD>(module.size()));
        if (!n || n >= module.size()) return E_FAIL;
        module.resize(n);
        auto folder = fs::path(module).parent_path();
        auto exe = folder / L"SVNWork.exe";
        auto subject = target;
        if (!subject.has_filename()) subject /= L".";
        auto args = L"\"" + exe.wstring() + L"\" \"" + subject.wstring() + L"\"";
        STARTUPINFOW si{sizeof(si)};
        PROCESS_INFORMATION process{};
        if (!CreateProcessW(exe.c_str(), args.data(), nullptr, nullptr, FALSE, 0, nullptr, folder.c_str(), &si, &process))
            return HRESULT_FROM_WIN32(GetLastError());
        CloseHandle(process.hThread);
        CloseHandle(process.hProcess);
        return S_OK;
    } catch (...) { return E_FAIL; }
};
OBJECT_ENTRY_AUTO(__uuidof(SVNWorkMenu), SVNWorkMenu)
extern "C" BOOL WINAPI DllMain(HINSTANCE, DWORD why, LPVOID reserved) {
    return shellModule.DllMain(why, reserved);
}
extern "C" HRESULT WINAPI DllGetClassObject(REFCLSID cls, REFIID iid, void** object) {
    return shellModule.DllGetClassObject(cls, iid, object);
}
extern "C" HRESULT WINAPI DllCanUnloadNow() { return shellModule.DllCanUnloadNow(); }
