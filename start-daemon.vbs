' TailSendBox - silent background launcher (no console window).
Option Explicit

Dim WshShell, fso, pythonw, script, workDir, command, localApp, pyRoot, subFolder, candidate

Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

workDir = fso.GetParentFolderName(WScript.ScriptFullName)
script = fso.BuildPath(workDir, "tailsend.py")
pythonw = ""

' Probe %LOCALAPPDATA%\Programs\Python\Python3*\pythonw.exe before falling back to PATH.
localApp = WshShell.ExpandEnvironmentStrings("%LOCALAPPDATA%")
pyRoot = fso.BuildPath(localApp, "Programs\Python")
If fso.FolderExists(pyRoot) Then
    For Each subFolder In fso.GetFolder(pyRoot).SubFolders
        candidate = fso.BuildPath(subFolder.Path, "pythonw.exe")
        If fso.FileExists(candidate) Then
            pythonw = candidate
        End If
    Next
End If
If pythonw = "" Then
    pythonw = "pythonw.exe"
End If

WshShell.CurrentDirectory = workDir
command = """" & pythonw & """ """ & script & """ serve"
' 0 = hidden window, False = do not wait for completion.
WshShell.Run command, 0, False
