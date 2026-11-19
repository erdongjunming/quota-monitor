' quota-monitor 桌面启动器：无窗口启动服务（若未运行）并打开面板
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
proj = fso.GetParentFolderName(WScript.ScriptFullName)

' 检查 8866 是否已有服务在监听
Set exec = sh.Exec("cmd /c netstat -ano | findstr :8866 | findstr LISTENING")
out = exec.StdOut.ReadAll

If InStr(out, "LISTENING") = 0 Then
    sh.CurrentDirectory = proj
    ' pythonw 无窗口后台运行 monitor.py
    sh.Run """E:\py项目\pythonw.exe"" monitor.py", 0, False
    WScript.Sleep 2500
End If

' 打开面板
sh.Run "http://127.0.0.1:8866", 1, False
