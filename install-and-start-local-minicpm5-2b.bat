@echo off
setlocal

REM MiniCPM5-2B is the 2B-class open-source SOTA checkpoint from the MiniCPM5
REM series: dense LlamaForCausalLM, 2,516,756,480 params (1.98B non-embedding),
REM 42 layers, GQA 16 Q / 2 KV, trained context 131,072.
REM
REM GPU-ONLY: every layer, the KV cache and all compute live in VRAM
REM (--gpu-layers 99 --kv-offload). Nothing is placed on the CPU or in system
REM RAM for inference, so host RAM speed is not a performance factor. The host
REM may still keep a read-only page cache of the .gguf file; that is ordinary
REM file caching, is evictable, and never computes anything.
REM No vision projector is loaded.
REM
REM VRAM budget at ctx 131072 (measured on an RTX 5080 Laptop, 16 GB): ~7.2 GB
REM   ~1.45 GB  weights (Q4_K_M)
REM   ~5.25 GB  KV cache, fp16
REM The KV cache is the dominant term and is fixed by the architecture:
REM   42 layers x 2 KV heads x 128 head_dim x 2 (K+V) x 2 bytes = ~43 KB/token.
REM If you need to free VRAM, switch --cache-type-k/--cache-type-v to q8_0
REM (~2.6 GB, ~4.1 GB total, negligible quality loss) or lower --ctx-size.
REM
REM Measured on this machine, MiniCPM5-2B-Q4_K_M, GPU-only, ctx 131072, f16 KV,
REM thinking disabled, min_p=0, 250-512 token generations:
REM   decode  (tok/s) by depth : short 279 | 8k 249 | 32k 160 | 100k  97
REM   prefill (tok/s) by depth :        8k 11154 | 32k 6972 | 100k 3194
REM
REM Note: on a 16 GB card this model and the 27B Qwen cannot both be
REM GPU-resident. Stop one with stop-local-qwen-server.bat before starting the
REM other.
set "LLAMA_SERVER=C:\LocalAI\llama.cpp\llama-server.exe"
set "MODEL_DIR=C:\LocalAI\models\MiniCPM5-2B-GGUF"
set "MODEL_NAME=MiniCPM5-2B-Q4_K_M.gguf"
set "MODEL=%MODEL_DIR%\%MODEL_NAME%"
set "HF_REPO=openbmb/MiniCPM5-2B-GGUF"
set "LOG_DIR=C:\LocalAI\logs"
set "LOG_FILE=%LOG_DIR%\minicpm5-2b-server.log"

REM --- token budget policy -------------------------------------------------
REM   ctx-size         131,072  the model's full trained context
REM   output budget     16,384  = 1/8 of ctx-size (keep in sync with
REM                             maxOutputTokens in VS Code chatLanguageModels.json)
REM   reasoning budget   8,192  = 1/2 of the output budget
REM
REM Why a reasoning budget is needed at all: MiniCPM's chat template has only a
REM binary enable_thinking switch (no effort levels), and left unrestricted the
REM model will happily spend the ENTIRE output budget inside <think> and return
REM an empty answer with finish_reason=length. Capping it at half the output
REM budget guarantees room for the real answer.
REM --reasoning-budget 0 does NOT disable thinking; use reasoning_effort="none"
REM from the client for that.
set "CTX_SIZE=131072"
set "OUTPUT_BUDGET=16384"
set "REASONING_BUDGET=8192"

if not exist "%LLAMA_SERVER%" (
  echo ERROR: llama-server.exe was not found: %LLAMA_SERVER%
  exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -Command "$listener = Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort 8080 -State Listen -ErrorAction SilentlyContinue; if ($listener) { $process = Get-Process -Id $listener.OwningProcess -ErrorAction SilentlyContinue; Write-Host ('A server is already listening on port 8080: ' + $process.ProcessName + ' (PID ' + $listener.OwningProcess + '). Stop it first with stop-local-qwen-server.bat.'); exit 1 }; exit 0"
if errorlevel 1 exit /b 1

if not exist "%MODEL_DIR%" mkdir "%MODEL_DIR%"

if not exist "%MODEL%" (
  where hf >nul 2>nul
  if errorlevel 1 (
    echo ERROR: Hugging Face CLI ^(hf^) is not installed or is not on PATH.
    exit /b 1
  )

  echo Downloading %MODEL_NAME% ...
  hf download %HF_REPO% %MODEL_NAME% --local-dir "%MODEL_DIR%"
  if errorlevel 1 exit /b 1
)

if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"

echo Starting MiniCPM5-2B at http://127.0.0.1:8080/v1 ...
echo Context: %CTX_SIZE% tokens ^| output budget %OUTPUT_BUDGET% ^| reasoning budget %REASONING_BUDGET% ^| VRAM only

powershell -NoProfile -ExecutionPolicy Bypass -Command "$args = @('--model','%MODEL%','--alias','minicpm5-2b-local','--host','127.0.0.1','--port','8080','--gpu-layers','99','--kv-offload','--ctx-size','%CTX_SIZE%','--reasoning-budget','%REASONING_BUDGET%','--parallel','1','--flash-attn','on','--cache-type-k','f16','--cache-type-v','f16','--jinja','--min-p','0.0','--log-file','%LOG_FILE%'); $server = Start-Process -FilePath '%LLAMA_SERVER%' -ArgumentList $args -WindowStyle Hidden -PassThru; Write-Host ('Started detached llama-server (PID ' + $server.Id + ').')"
if errorlevel 1 exit /b 1

powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Sleep -Seconds 3; try { $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8080/health' -TimeoutSec 5; if ($health.status -eq 'ok') { Write-Host 'Server is ready.'; exit 0 } } catch {}; Write-Host 'Server is still loading. Check C:\LocalAI\logs\minicpm5-2b-server.log.'; exit 0"
