// Build from an x64 Native Tools prompt with MSVC and ATL:
// cl /EHsc /std:c++17 /O2 /MT /LD /D_WINDLL /utf-8 SvnCommitMenu.cpp /link /EXPORT:DllCanUnloadNow /EXPORT:DllGetClassObject shell32.lib ole32.lib user32.lib advapi32.lib
#include <atlbase.h>
#include <atlcom.h>
#include <shlobj.h>
#include <filesystem>
#include <memory>
#include <strsafe.h>

namespace fs = std::filesystem;

fs::path workingCopy(IShellItem* item, fs::path& selected) {
    PWSTR raw = nullptr;
    if (FAILED(item->GetDisplayName(SIGDN_FILESYSPATH, &raw)))
        return {};
    std::unique_ptr<wchar_t, decltype(&CoTaskMemFree)> name(raw, CoTaskMemFree);
    fs::path dir(name.get());
    DWORD attr = GetFileAttributesW(dir.c_str());
    if (attr == INVALID_FILE_ATTRIBUTES)
        return {};
    selected = dir;
    if (!(attr & FILE_ATTRIBUTE_DIRECTORY))
        dir = dir.parent_path();
    for (; !dir.empty(); dir = dir.parent_path()) {
        DWORD marker = GetFileAttributesW((dir / L".svn" / L"wc.db").c_str());
        if (marker != INVALID_FILE_ATTRIBUTES && !(marker & FILE_ATTRIBUTE_DIRECTORY))
            return dir;
        if (dir == dir.root_path())
            break;
    }
    return {};
}

class ShellModule : public ATL::CAtlDllModuleT<ShellModule> {};
ShellModule shellModule;

fs::path tortoiseProc() {
    wchar_t path[32768];
    DWORD size = sizeof(path);
    if (RegGetValueW(HKEY_LOCAL_MACHINE, L"Software\\TortoiseSVN", L"ProcPath",
                     RRF_RT_REG_SZ, nullptr, path, &size) != ERROR_SUCCESS)
        return {};
    DWORD attr = GetFileAttributesW(path);
    return attr != INVALID_FILE_ATTRIBUTES && !(attr & FILE_ATTRIBUTE_DIRECTORY) ? fs::path(path) : fs::path();
}

constexpr const char* verbs[] = {"SvnCommitLocalIgnore", "SvnCommitTortoise"};
constexpr const wchar_t* wideVerbs[] = {L"SvnCommitLocalIgnore", L"SvnCommitTortoise"};

class ATL_NO_VTABLE __declspec(uuid("A56D00C8-6AB2-479A-B4DE-735E6192E734")) CommitMenu :
    public ATL::CComObjectRootEx<ATL::CComSingleThreadModel>,
    public ATL::CComCoClass<CommitMenu, &__uuidof(CommitMenu)>,
    public IShellExtInit, public IContextMenu {
    fs::path root;
    fs::path selected;
    fs::path tortoise;
public:
    DECLARE_NO_REGISTRY()
    DECLARE_NOT_AGGREGATABLE(CommitMenu)
    BEGIN_COM_MAP(CommitMenu)
        COM_INTERFACE_ENTRY(IShellExtInit)
        COM_INTERFACE_ENTRY(IContextMenu)
    END_COM_MAP()
    STDMETHOD(Initialize)(PCIDLIST_ABSOLUTE folder, IDataObject* data, HKEY) override try {
        root.clear();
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
        if (item) root = workingCopy(item, selected);
        if (!root.empty()) tortoise = tortoiseProc();
        return S_OK;
    } catch (...) { return E_FAIL; }

    STDMETHOD(QueryContextMenu)(HMENU menu, UINT index, UINT first, UINT last, UINT flags) override {
        if (root.empty() || first > last || (flags & (CMF_DEFAULTONLY | CMF_NOVERBS)))
            return S_OK;
        if (!InsertMenuW(menu, index, MF_BYPOSITION | MF_STRING, first, L"SVN Work - Commit (.svnignore)"))
            return E_FAIL;
        if (!tortoise.empty() && first < last &&
            InsertMenuW(menu, index, MF_BYPOSITION | MF_STRING, first + 1, L"SVN Commit..."))
            return MAKE_HRESULT(SEVERITY_SUCCESS, 0, 2);
        return MAKE_HRESULT(SEVERITY_SUCCESS, 0, 1);
    }

    STDMETHOD(GetCommandString)(UINT_PTR id, UINT flags, UINT*, LPSTR out, UINT length) override {
        if (id > 1 || (id == 1 && tortoise.empty())) return E_INVALIDARG;
        if (flags == GCS_VERBW) return StringCchCopyW(reinterpret_cast<LPWSTR>(out), length, wideVerbs[id]);
        if (flags == GCS_VERBA) return StringCchCopyA(out, length, verbs[id]);
        if (flags == GCS_VALIDATEW || flags == GCS_VALIDATEA) return S_OK;
        return E_NOTIMPL;
    }

    STDMETHOD(InvokeCommand)(LPCMINVOKECOMMANDINFO info) override try {
        if (!info || root.empty()) return E_INVALIDARG;
        auto ex = reinterpret_cast<const CMINVOKECOMMANDINFOEX*>(info);
        ULONG_PTR id;
        if (info->cbSize >= sizeof(*ex) && (info->fMask & CMIC_MASK_UNICODE) && !IS_INTRESOURCE(ex->lpVerbW)) {
            for (id = 0; id < 2 && _wcsicmp(ex->lpVerbW, wideVerbs[id]); ++id) {}
        } else if (IS_INTRESOURCE(info->lpVerb)) {
            id = reinterpret_cast<ULONG_PTR>(info->lpVerb);
        } else {
            for (id = 0; id < 2 && _stricmp(info->lpVerb, verbs[id]); ++id) {}
        }
        if (id > 1 || (id == 1 && tortoise.empty())) return E_INVALIDARG;
        std::wstring module(32768, L'\0');
        DWORD n = GetModuleFileNameW(ATL::_AtlBaseModule.GetModuleInstance(), module.data(), static_cast<DWORD>(module.size()));
        if (!n || n >= module.size()) return E_FAIL;
        module.resize(n);
        auto folder = fs::path(module).parent_path();
        bool native = id == 1;
        auto exe = native ? tortoise : folder / L"SvnCommit.exe";
        auto subject = native ? selected : root;
        if (!subject.has_filename()) subject /= L".";
        auto args = L"\"" + exe.wstring() + (native ? L"\" /command:commit /path:\"" : L"\" \"")
                    + subject.wstring() + L"\"";
        STARTUPINFOW si{sizeof(si)};
        PROCESS_INFORMATION process{};
        if (!CreateProcessW(exe.c_str(), args.data(), nullptr, nullptr, FALSE, 0, nullptr, folder.c_str(), &si, &process))
            return HRESULT_FROM_WIN32(GetLastError());
        CloseHandle(process.hThread);
        CloseHandle(process.hProcess);
        return S_OK;
    } catch (...) { return E_FAIL; }
};
OBJECT_ENTRY_AUTO(__uuidof(CommitMenu), CommitMenu)
extern "C" BOOL WINAPI DllMain(HINSTANCE, DWORD why, LPVOID reserved) {
    return shellModule.DllMain(why, reserved);
}
extern "C" HRESULT WINAPI DllGetClassObject(REFCLSID cls, REFIID iid, void** object) {
    return shellModule.DllGetClassObject(cls, iid, object);
}
extern "C" HRESULT WINAPI DllCanUnloadNow() { return shellModule.DllCanUnloadNow(); }
