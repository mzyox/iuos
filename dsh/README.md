# DeepSeek Harness for IUOS

Install `@deepseek-ai/dsh` version `0.2.2-rc.1`. Start the IUOS kernel so its Streamable HTTP MCP endpoint is available at `http://127.0.0.1:8000/mcp`. From the IUOS repository root, run in PowerShell:

```powershell
$env:DSH_HOME = Join-Path $PWD '.tmp/dsh-home'
dsh web --patch dsh/cordis.patch.yml --port 3080
```

Set `IUOS_MCP_URL` before launch to use a different IUOS MCP endpoint. The overlay adds the eight `mcp__iuos__` tools and the shift scheduling and fault recovery skills. An operator reviews staged changes in the IUOS Approval Panel using the reported `approval_id`.

To check patch composition, run `dsh web --patch dsh/cordis.patch.yml --dump-config` with the same `DSH_HOME`.
