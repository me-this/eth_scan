# ETH Arbitrage Opportunity Logger

Read-only observer. Scans live Ethereum mainnet DEX prices every 15 seconds,
computes fee- and slippage-adjusted round-trip profit (including real gas
cost), and logs every candidate opportunity to a CSV file.

**No wallet key is used anywhere in this script. No transaction is ever
submitted. It only reads public blockchain data.**

---

## What it produces

Two files, written to `Documents\eth_arb_logs\` (created automatically if it
doesn't exist), timestamped so repeated runs never overwrite each other:

- `opportunities_YYYYMMDD_HHMMSS.csv` — one row per candidate opportunity found,
  whether or not it clears the profit threshold. Every row is flushed to disk
  immediately, so a crash mid-run never loses more than the current row.
- `run_log_YYYYMMDD_HHMMSS.log` — full run log: connections, errors, retries,
  periodic summaries. Same content also prints to the terminal live.

---

## Step-by-step: Windows VPS, from clone to running

### 1. Install Python (if not already installed)

Open **PowerShell** on the VPS and check:

```powershell
python --version
```

If that fails or shows Python 2.x, install Python 3.11+ from
[python.org/downloads](https://www.python.org/downloads/) — during install,
check the box **"Add python.exe to PATH"**. Then close and reopen PowerShell.

### 2. Install Git (if not already installed)

```powershell
git --version
```

If missing, install from [git-scm.com/download/win](https://git-scm.com/download/win)
(default options are fine). Close and reopen PowerShell after installing.

### 3. Clone the repo

```powershell
cd $HOME\Documents
git clone <YOUR_GITHUB_REPO_URL> eth-arb-logger
cd eth-arb-logger
```

### 4. Create a virtual environment and install dependencies

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
```

If PowerShell blocks the activation script with an execution-policy error, run this once:

```powershell
Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
```

then retry the activation line above. With the venv active (you'll see `(venv)`
at the start of the prompt):

```powershell
pip install -r requirements.txt
```

### 5. Do a short test run first — don't commit to 5 hours blind

Before the real run, open `scanner.py`, find this line near the top:

```python
RUN_DURATION_HOURS = 5.0
```

Temporarily change it to `0.05` (about 3 minutes) and save. Then run:

```powershell
python scanner.py
```

Watch the terminal. You should see:
- `Connected via https://...`
- `Loaded N validated ERC20 tokens`
- `Using N validated DEXes`
- periodic scan activity, and after ~3 minutes, a `RUN COMPLETE` summary

Check that `Documents\eth_arb_logs\` now contains a `.csv` and a `.log` file,
and that the CSV has a header row plus (possibly zero, that's fine) data rows.
**This confirms the whole pipeline works before you spend 5 real hours on it.**

### 6. Set it back to a real run

Edit `scanner.py` again, set:

```python
RUN_DURATION_HOURS = 5.0
```

Save the file.

### 7. Run it so it survives a dropped RDP connection

If you just run `python scanner.py` in a normal RDP session and then
disconnect RDP (not log off — just disconnect), the process **keeps running**
on most Windows Server VPS configurations, since disconnecting doesn't end
the session the way logging off does. But to be safe, use one of these:

**Option A — simplest, just don't log off:**
```powershell
python scanner.py
```
Then disconnect the RDP window (X the window or minimize the connection) —
don't click "Sign out" / "Log off" inside Windows itself. Reconnect later to
check progress.

**Option B — more robust, detached background process:**
```powershell
Start-Process python -ArgumentList "scanner.py" -WorkingDirectory "$PWD" -WindowStyle Hidden
```
This starts it fully detached from your terminal session. To check it's
still running later:
```powershell
Get-Process python
```
To check progress without stopping it, just open the latest `.log` file in
`Documents\eth_arb_logs\` — it's plain text, safe to open while the script
is still writing to it.

### 8. After 5 hours

Open the `.csv` in Excel or any spreadsheet tool. Columns to look at first:

- `meets_threshold` — filter to `TRUE` to see only opportunities that would
  have cleared the $25 net profit bar
- `net_profit_usd` — sort descending to find the best candidates seen
- `token_in_symbol` / `token_out_symbol` / `dex_buy` / `dex_sell` — see which
  pairs and DEX combinations produced any signal at all

Bring the CSV back here and we'll go through what it actually shows.

---

## Configuration reference

All tunable values are constants near the top of `scanner.py`:

| Constant | Meaning |
|---|---|
| `RUN_DURATION_HOURS` | Total run length |
| `SCAN_INTERVAL_SECONDS` | Delay between scan cycles |
| `MIN_POOL_LIQUIDITY_USD` | Pools shallower than this are ignored |
| `PROFIT_THRESHOLD_USD` | Net profit bar for "meets_threshold" |
| `FLASHLOAN_GAS_UNITS_2HOP` | Gas estimate for a 2-swap flash loan round trip |
| `PROBE_SIZE_USD` | Cheap test-trade size used before full optimization |
| `TOKEN_CATALOG` / `DEX_CATALOG` | Tokens and DEXes scanned |

---

## Safety notes

- This script never imports a private key, never signs a transaction, and
  never calls anything that could move funds. It only calls `.call()`
  (read-only) against public contracts.
- If you later move to the executor contract, that is a **separate,
  much higher-stakes step** — treat this logging run as informational only.
