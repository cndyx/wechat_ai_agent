use anyhow::Result;
use bridge::codex_client::CodexClient;
use std::{process::Command, time::Duration};

// A local, hidden stdio fixture. No CLI lookup, user profile or model connection.
pub fn fake_codex(scenario: &str) -> Result<CodexClient> {
    let init = r#"
        $ErrorActionPreference = 'Stop'
        [Console]::InputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
        function Receive-Rpc($name, $reply) {
            $r = [Console]::ReadLine() | ConvertFrom-Json
            if ($r.method -ne $name) { throw "Expected $name" }
            if ($reply) { [Console]::WriteLine('{"id":' + $r.id + ',' + $reply + '}') }
            $r.params
        }
        function Complete-Turn($thread, $turn, $text) {
            [Console]::WriteLine('{"method":"item/completed","params":{"threadId":"' + $thread + '","turnId":"' + $turn + '","item":{"type":"agentMessage","text":"' + $text + '","phase":"final_answer"}}}')
            [Console]::WriteLine('{"method":"turn/completed","params":{"threadId":"' + $thread + '","turn":{"id":"' + $turn + '","status":"completed"}}}')
        }
        $null = Receive-Rpc initialize '"result":{}'
        $null = Receive-Rpc initialized
    "#;
    let mut cmd = Command::new("powershell.exe");
    cmd.args([
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        &format!("{init}\n{scenario}\n$null = [Console]::ReadLine()"),
    ]);
    CodexClient::spawn(cmd, Duration::from_secs(8))
}
