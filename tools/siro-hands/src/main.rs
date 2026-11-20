//! siro-hands: one JSON request per stdin line, one JSON reply per stdout line.
//!
//! Requests (`op`):
//! - `windows`                         visible top-level windows (hwnd, title, process, rect)
//! - `tree {hwnd?, max?}`              UI Automation elements of a window (default: foreground);
//!   each gets an `id` valid until the next `tree`
//! - `invoke {id}`                     press / toggle / select / expand the element
//! - `set_text {id, text}`             set an edit field's value
//! - `focus {hwnd}`                    bring a window to the front
//! - `key {keys}`                    press a key combo on the focused window, e.g. "enter", "ctrl+s"
//! - `launch {target}`                 open an app, file, folder or URL (ShellExecute)
//! - `idle`                           seconds since the owner's last keyboard/mouse input
//! - `ping`
//!
//! It never decides anything: SIRO's backend chooses what to do and applies the safety rules.

use serde::Serialize;
use serde_json::{Value, json};
use std::io::{BufRead, Write};

#[derive(Serialize, Clone)]
struct WindowInfo {
    hwnd: i64,
    title: String,
    process: String,
    rect: [i32; 4],
    foreground: bool,
}

#[cfg_attr(not(windows), allow(dead_code))]
#[derive(Serialize, Clone)]
struct Element {
    id: usize,
    depth: usize,
    role: String,
    name: String,
    value: Option<String>,
    rect: [i32; 4],
    enabled: bool,
    actions: Vec<&'static str>,
}

fn main() {
    let mut hands = match platform::Hands::new() {
        Ok(hands) => hands,
        Err(error) => {
            println!(
                "{}",
                json!({"ok": false, "error": format!("init: {error}")})
            );
            std::process::exit(1);
        }
    };
    let stdin = std::io::stdin();
    let mut out = std::io::stdout().lock();
    for line in stdin.lock().lines() {
        let Ok(line) = line else { break };
        let line = line.trim_start_matches('\u{feff}').to_string();
        if line.trim().is_empty() {
            continue;
        }
        let reply = match serde_json::from_str::<Value>(&line) {
            Ok(request) => handle(&mut hands, &request),
            Err(error) => json!({"ok": false, "error": format!("bad json: {error}")}),
        };
        let _ = writeln!(out, "{reply}");
        let _ = out.flush();
    }
}

fn handle(hands: &mut platform::Hands, request: &Value) -> Value {
    let op = request.get("op").and_then(Value::as_str).unwrap_or("");
    let id = || {
        request
            .get("id")
            .and_then(Value::as_u64)
            .map(|v| v as usize)
    };
    let result = match op {
        "ping" => Ok(json!({"pong": true})),
        "idle" => hands.idle().map(|seconds| json!({"idle_seconds": seconds})),
        "windows" => hands.windows().map(|w| json!({"windows": w})),
        "tree" => {
            let hwnd = request.get("hwnd").and_then(Value::as_i64);
            let max = request
                .get("max")
                .and_then(Value::as_u64)
                .unwrap_or(300)
                .min(1500) as usize;
            hands.tree(hwnd, max)
        }
        "invoke" => match id() {
            Some(id) => hands.invoke(id).map(|how| json!({"done": how})),
            None => Err("invoke needs id".into()),
        },
        "set_text" => match (id(), request.get("text").and_then(Value::as_str)) {
            (Some(id), Some(text)) => hands
                .set_text(id, text)
                .map(|_| json!({"done": "set_text"})),
            _ => Err("set_text needs id and text".into()),
        },
        "focus" => match request.get("hwnd").and_then(Value::as_i64) {
            Some(hwnd) => hands.focus(hwnd).map(|front| json!({"foreground": front})),
            None => Err("focus needs hwnd".into()),
        },
        "key" => match request.get("keys").and_then(Value::as_str) {
            Some(keys) => hands.key(keys).map(|_| json!({"done": "key"})),
            None => Err("key needs keys".into()),
        },
        "launch" => match request.get("target").and_then(Value::as_str) {
            Some(target) if !target.trim().is_empty() => {
                hands.launch(target).map(|_| json!({"launched": target}))
            }
            _ => Err("launch needs target".into()),
        },
        other => Err(format!("unknown op: {other}")),
    };
    match result {
        Ok(Value::Object(mut map)) => {
            map.insert("ok".into(), Value::Bool(true));
            Value::Object(map)
        }
        Ok(other) => json!({"ok": true, "result": other}),
        Err(error) => json!({"ok": false, "error": error}),
    }
}

#[cfg(not(windows))]
mod platform {
    use super::*;
    pub struct Hands;
    const MSG: &str = "siro-hands only works on Windows";
    impl Hands {
        pub fn new() -> Result<Self, String> {
            Ok(Hands)
        }
        pub fn windows(&mut self) -> Result<Vec<WindowInfo>, String> {
            Err(MSG.into())
        }
        pub fn tree(&mut self, _: Option<i64>, _: usize) -> Result<Value, String> {
            Err(MSG.into())
        }
        pub fn invoke(&mut self, _: usize) -> Result<&'static str, String> {
            Err(MSG.into())
        }
        pub fn set_text(&mut self, _: usize, _: &str) -> Result<(), String> {
            Err(MSG.into())
        }
        pub fn focus(&mut self, _: i64) -> Result<bool, String> {
            Err(MSG.into())
        }
        pub fn launch(&mut self, _: &str) -> Result<(), String> {
            Err(MSG.into())
        }
        pub fn key(&mut self, _: &str) -> Result<(), String> {
            Err(MSG.into())
        }
        pub fn idle(&mut self) -> Result<u64, String> {
            Err(MSG.into())
        }
    }
}

#[cfg(windows)]
mod platform {
    use super::*;
    use windows::Win32::Foundation::{CloseHandle, HWND, LPARAM, RECT};
    use windows::Win32::System::Com::{
        CLSCTX_INPROC_SERVER, COINIT_MULTITHREADED, CoCreateInstance, CoInitializeEx,
    };
    use windows::Win32::System::SystemInformation::GetTickCount;
    use windows::Win32::System::Threading::{
        OpenProcess, PROCESS_NAME_WIN32, PROCESS_QUERY_LIMITED_INFORMATION,
        QueryFullProcessImageNameW,
    };
    use windows::Win32::UI::Accessibility::*;
    use windows::Win32::UI::Input::KeyboardAndMouse::{
        INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE, KEYBD_EVENT_FLAGS, KEYBDINPUT,
        GetLastInputInfo, KEYEVENTF_KEYUP, LASTINPUTINFO, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, MOUSEINPUT, SendInput,
        VIRTUAL_KEY,
    };
    use windows::Win32::UI::Shell::ShellExecuteW;
    use windows::Win32::UI::WindowsAndMessaging::{
        EnumWindows, GetForegroundWindow, GetWindowRect, GetWindowTextLengthW, GetWindowTextW,
        GetWindowThreadProcessId, IsIconic, IsWindowVisible, SW_RESTORE, SW_SHOWNORMAL,
        SetCursorPos, SetForegroundWindow, ShowWindow,
    };
    use windows::core::{BOOL, BSTR, HSTRING, PWSTR, w};

    pub struct Hands {
        automation: IUIAutomation,
        last: Vec<IUIAutomationElement>,
    }

    fn err(error: windows::core::Error) -> String {
        error.message().to_string()
    }

    fn rect4(r: RECT) -> [i32; 4] {
        [r.left, r.top, r.right - r.left, r.bottom - r.top]
    }

    fn hwnd_of(value: i64) -> HWND {
        HWND(value as isize as *mut core::ffi::c_void)
    }

    fn process_name(hwnd: HWND) -> String {
        unsafe {
            let mut pid = 0u32;
            GetWindowThreadProcessId(hwnd, Some(&mut pid));
            let Ok(handle) = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid) else {
                return String::new();
            };
            let mut buffer = [0u16; 1024];
            let mut size = buffer.len() as u32;
            let ok = QueryFullProcessImageNameW(
                handle,
                PROCESS_NAME_WIN32,
                PWSTR(buffer.as_mut_ptr()),
                &mut size,
            )
            .is_ok();
            let _ = CloseHandle(handle);
            if !ok {
                return String::new();
            }
            let path = String::from_utf16_lossy(&buffer[..size as usize]);
            path.rsplit('\\').next().unwrap_or("").to_lowercase()
        }
    }

    fn title(hwnd: HWND) -> String {
        unsafe {
            let length = GetWindowTextLengthW(hwnd);
            if length <= 0 {
                return String::new();
            }
            let mut buffer = vec![0u16; length as usize + 1];
            let copied = GetWindowTextW(hwnd, &mut buffer);
            String::from_utf16_lossy(&buffer[..copied.max(0) as usize])
        }
    }

    unsafe extern "system" fn collect(hwnd: HWND, data: LPARAM) -> BOOL {
        unsafe {
            let list = &mut *(data.0 as *mut Vec<HWND>);
            if IsWindowVisible(hwnd).as_bool() && GetWindowTextLengthW(hwnd) > 0 {
                list.push(hwnd);
            }
        }
        BOOL(1)
    }

    #[allow(non_upper_case_globals)]
    fn role(control: UIA_CONTROLTYPE_ID) -> &'static str {
        match control {
            UIA_ButtonControlTypeId => "button",
            UIA_CheckBoxControlTypeId => "checkbox",
            UIA_ComboBoxControlTypeId => "combobox",
            UIA_EditControlTypeId => "edit",
            UIA_HyperlinkControlTypeId => "link",
            UIA_ListItemControlTypeId => "listitem",
            UIA_ListControlTypeId => "list",
            UIA_MenuItemControlTypeId => "menuitem",
            UIA_MenuBarControlTypeId => "menubar",
            UIA_RadioButtonControlTypeId => "radio",
            UIA_TabItemControlTypeId => "tab",
            UIA_TextControlTypeId => "text",
            UIA_TreeItemControlTypeId => "treeitem",
            UIA_DocumentControlTypeId => "document",
            UIA_WindowControlTypeId => "window",
            UIA_PaneControlTypeId => "pane",
            UIA_GroupControlTypeId => "group",
            UIA_DataItemControlTypeId => "dataitem",
            UIA_SplitButtonControlTypeId => "splitbutton",
            UIA_ImageControlTypeId => "image",
            UIA_ToolBarControlTypeId => "toolbar",
            UIA_TitleBarControlTypeId => "titlebar",
            _ => "other",
        }
    }

    impl Hands {
        pub fn new() -> Result<Self, String> {
            unsafe {
                let _ = CoInitializeEx(None, COINIT_MULTITHREADED);
                let automation: IUIAutomation =
                    CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER).map_err(err)?;
                Ok(Hands {
                    automation,
                    last: Vec::new(),
                })
            }
        }

        pub fn windows(&mut self) -> Result<Vec<WindowInfo>, String> {
            let mut handles: Vec<HWND> = Vec::new();
            unsafe {
                EnumWindows(Some(collect), LPARAM(&mut handles as *mut _ as isize)).map_err(err)?;
                let front = GetForegroundWindow();
                Ok(handles
                    .into_iter()
                    .map(|h| {
                        let mut r = RECT::default();
                        let _ = GetWindowRect(h, &mut r);
                        WindowInfo {
                            hwnd: h.0 as isize as i64,
                            title: title(h),
                            process: process_name(h),
                            rect: rect4(r),
                            foreground: h == front,
                        }
                    })
                    .collect())
            }
        }

        pub fn tree(&mut self, hwnd: Option<i64>, max: usize) -> Result<Value, String> {
            unsafe {
                let handle = match hwnd {
                    Some(value) => hwnd_of(value),
                    None => GetForegroundWindow(),
                };
                let root = self.automation.ElementFromHandle(handle).map_err(err)?;
                let walker = self.automation.ControlViewWalker().map_err(err)?;
                self.last.clear();
                let mut elements: Vec<Element> = Vec::new();
                let mut stack: Vec<(IUIAutomationElement, usize)> = vec![(root, 0)];
                let mut truncated = false;
                while let Some((element, depth)) = stack.pop() {
                    if elements.len() >= max {
                        truncated = true;
                        break;
                    }
                    let offscreen = element
                        .CurrentIsOffscreen()
                        .map(|b| b.as_bool())
                        .unwrap_or(false);
                    if (!offscreen || depth == 0)
                        && let Some(info) = describe(&element, self.last.len(), depth)
                    {
                        elements.push(info);
                        self.last.push(element.clone());
                    }
                    if depth < 30 {
                        let mut children = Vec::new();
                        let mut child = walker.GetFirstChildElement(&element).ok();
                        while let Some(current) = child {
                            child = walker.GetNextSiblingElement(&current).ok();
                            children.push(current);
                        }
                        for current in children.into_iter().rev() {
                            stack.push((current, depth + 1));
                        }
                    }
                }
                Ok(json!({
                    "hwnd": handle.0 as isize as i64,
                    "title": title(handle),
                    "process": process_name(handle),
                    "elements": elements,
                    "truncated": truncated,
                }))
            }
        }

        fn element(&self, id: usize) -> Result<&IUIAutomationElement, String> {
            self.last
                .get(id)
                .ok_or_else(|| format!("no element {id}; call tree first"))
        }

        pub fn invoke(&mut self, id: usize) -> Result<&'static str, String> {
            let element = self.element(id)?;
            unsafe {
                if let Ok(p) =
                    element.GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId)
                {
                    p.Invoke().map_err(err)?;
                    return Ok("invoke");
                }
                if let Ok(p) =
                    element.GetCurrentPatternAs::<IUIAutomationTogglePattern>(UIA_TogglePatternId)
                {
                    p.Toggle().map_err(err)?;
                    return Ok("toggle");
                }
                if let Ok(p) = element.GetCurrentPatternAs::<IUIAutomationSelectionItemPattern>(
                    UIA_SelectionItemPatternId,
                ) {
                    p.Select().map_err(err)?;
                    return Ok("select");
                }
                if let Ok(p) = element.GetCurrentPatternAs::<IUIAutomationExpandCollapsePattern>(
                    UIA_ExpandCollapsePatternId,
                ) {
                    p.Expand().map_err(err)?;
                    return Ok("expand");
                }
                // Last resort: a real click in the middle of the element.
                let r = element.CurrentBoundingRectangle().map_err(err)?;
                if r.right <= r.left || r.bottom <= r.top {
                    return Err("element has no clickable area".into());
                }
                let _ = element.SetFocus();
                SetCursorPos((r.left + r.right) / 2, (r.top + r.bottom) / 2).map_err(err)?;
                let click = |flags| INPUT {
                    r#type: INPUT_MOUSE,
                    Anonymous: INPUT_0 {
                        mi: MOUSEINPUT {
                            dwFlags: flags,
                            ..Default::default()
                        },
                    },
                };
                let inputs = [click(MOUSEEVENTF_LEFTDOWN), click(MOUSEEVENTF_LEFTUP)];
                if SendInput(&inputs, size_of::<INPUT>() as i32) != 2 {
                    return Err("SendInput was blocked".into());
                }
                Ok("click")
            }
        }

        pub fn set_text(&mut self, id: usize, text: &str) -> Result<(), String> {
            let element = self.element(id)?;
            unsafe {
                let pattern = element
                    .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                    .map_err(|_| "element does not accept text".to_string())?;
                pattern.SetValue(&BSTR::from(text)).map_err(err)
            }
        }

        pub fn focus(&mut self, hwnd: i64) -> Result<bool, String> {
            unsafe {
                let handle = hwnd_of(hwnd);
                if IsIconic(handle).as_bool() {
                    let _ = ShowWindow(handle, SW_RESTORE);
                }
                let _ = SetForegroundWindow(handle);
                std::thread::sleep(std::time::Duration::from_millis(150));
                Ok(GetForegroundWindow() == handle)
            }
        }

        pub fn key(&mut self, keys: &str) -> Result<(), String> {
            let codes: Vec<u16> = keys
                .split('+')
                .map(|part| virtual_key(part).ok_or_else(|| format!("unknown key: {part}")))
                .collect::<Result<_, _>>()?;
            if codes.is_empty() || codes.len() > 4 {
                return Err("key needs 1-4 keys".into());
            }
            let event = |vk: u16, up: bool| INPUT {
                r#type: INPUT_KEYBOARD,
                Anonymous: INPUT_0 {
                    ki: KEYBDINPUT {
                        wVk: VIRTUAL_KEY(vk),
                        dwFlags: if up {
                            KEYEVENTF_KEYUP
                        } else {
                            KEYBD_EVENT_FLAGS(0)
                        },
                        ..Default::default()
                    },
                },
            };
            let mut inputs: Vec<INPUT> = codes.iter().map(|&c| event(c, false)).collect();
            inputs.extend(codes.iter().rev().map(|&c| event(c, true)));
            let sent = unsafe { SendInput(&inputs, size_of::<INPUT>() as i32) };
            if sent as usize != inputs.len() {
                return Err("SendInput was blocked".into());
            }
            Ok(())
        }

        pub fn idle(&mut self) -> Result<u64, String> {
            unsafe {
                let mut info = LASTINPUTINFO {
                    cbSize: std::mem::size_of::<LASTINPUTINFO>() as u32,
                    dwTime: 0,
                };
                if !GetLastInputInfo(&mut info).as_bool() {
                    return Err("GetLastInputInfo failed".into());
                }
                Ok(u64::from(GetTickCount().wrapping_sub(info.dwTime)) / 1000)
            }
        }

        pub fn launch(&mut self, target: &str) -> Result<(), String> {
            unsafe {
                let result = ShellExecuteW(
                    None,
                    w!("open"),
                    &HSTRING::from(target),
                    None,
                    None,
                    SW_SHOWNORMAL,
                );
                if result.0 as isize <= 32 {
                    return Err(format!("could not open {target}"));
                }
                Ok(())
            }
        }
    }

    fn virtual_key(name: &str) -> Option<u16> {
        let lower = name.trim().to_lowercase();
        let code = match lower.as_str() {
            "enter" | "return" => 0x0D,
            "tab" => 0x09,
            "esc" | "escape" => 0x1B,
            "backspace" => 0x08,
            "delete" | "del" => 0x2E,
            "space" => 0x20,
            "up" => 0x26,
            "down" => 0x28,
            "left" => 0x25,
            "right" => 0x27,
            "home" => 0x24,
            "end" => 0x23,
            "pageup" => 0x21,
            "pagedown" => 0x22,
            "ctrl" | "control" => 0x11,
            "alt" => 0x12,
            "shift" => 0x10,
            "win" => 0x5B,
            _ => {
                let mut chars = lower.chars();
                match (chars.next(), chars.next()) {
                    (Some(c), None) if c.is_ascii_alphanumeric() => c.to_ascii_uppercase() as u16,
                    _ if lower.starts_with('f') => {
                        let n: u16 = lower[1..].parse().ok()?;
                        if (1..=12).contains(&n) {
                            0x6F + n
                        } else {
                            return None;
                        }
                    }
                    _ => return None,
                }
            }
        };
        Some(code)
    }

    unsafe fn describe(element: &IUIAutomationElement, id: usize, depth: usize) -> Option<Element> {
        unsafe {
            let control = element.CurrentControlType().ok()?;
            let name = element
                .CurrentName()
                .map(|b| b.to_string())
                .unwrap_or_default();
            let role = role(control);
            // Unnamed layout containers add noise without anything to act on.
            if name.is_empty() && matches!(role, "pane" | "group" | "other" | "image") && depth > 0
            {
                return None;
            }
            let mut actions = Vec::new();
            if element
                .GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId)
                .is_ok()
            {
                actions.push("invoke");
            }
            if element
                .GetCurrentPatternAs::<IUIAutomationTogglePattern>(UIA_TogglePatternId)
                .is_ok()
            {
                actions.push("toggle");
            }
            if element
                .GetCurrentPatternAs::<IUIAutomationSelectionItemPattern>(
                    UIA_SelectionItemPatternId,
                )
                .is_ok()
            {
                actions.push("select");
            }
            if element
                .GetCurrentPatternAs::<IUIAutomationExpandCollapsePattern>(
                    UIA_ExpandCollapsePatternId,
                )
                .is_ok()
            {
                actions.push("expand");
            }
            let value = element
                .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                .ok()
                .map(|p| {
                    actions.push("set_text");
                    p.CurrentValue().map(|b| b.to_string()).unwrap_or_default()
                })
                .map(|v| v.chars().take(200).collect());
            Some(Element {
                id,
                depth,
                role: role.to_string(),
                name: name.chars().take(120).collect(),
                value,
                rect: element
                    .CurrentBoundingRectangle()
                    .map(rect4)
                    .unwrap_or([0; 4]),
                enabled: element
                    .CurrentIsEnabled()
                    .map(|b| b.as_bool())
                    .unwrap_or(false),
                actions,
            })
        }
    }
}
