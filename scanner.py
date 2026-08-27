"""
ETHEREUM MAINNET DEX ARBITRAGE OPPORTUNITY LOGGER
====================================================
Purpose: OBSERVE ONLY. No funds are ever moved. No wallet key is used.
This script scans live Ethereum mainnet DEX prices, computes fee- and
slippage-adjusted round-trip profit (accounting for real gas cost),
and logs EVERY candidate result to a CSV file for later analysis.

Run this for a fixed duration (default 5 hours) to answer one question:
"How often, and by how much, does a real profitable opportunity appear?"

Nothing here submits a transaction. It is 100% read-only against public RPCs.
"""

import csv
import itertools
import logging
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

import requests
from eth_abi import decode as abi_decode
from web3 import Web3

# ============================================================
# CONFIG — tune these before a long run
# ============================================================

RUN_DURATION_HOURS = 5.0
SCAN_INTERVAL_SECONDS = 15
SUMMARY_EVERY_N_SCANS = 20          # print a running summary periodically
MAX_CONSECUTIVE_RPC_FAILURES = 10   # if the RPC layer fails this many scans in a row, stop (something's wrong)

MIN_POOL_LIQUIDITY_USD = 20_000
PROFIT_THRESHOLD_USD = 25.0         # "would this be worth executing" bar
FLASHLOAN_GAS_UNITS_2HOP = 400_000  # rough estimate for Balancer flash loan (0% fee) + 2 swaps
MAX_POOL_FRACTION = 0.10
TERNARY_ITERATIONS = 8
PROBE_SIZE_USD = 500

RPC_CANDIDATES = [
    "https://eth.llamarpc.com",
    "https://ethereum-rpc.publicnode.com",
    "https://eth.meowrpc.com",
    "https://rpc.ankr.com/eth",
    "https://eth.drpc.org",
]

# Curated token list: symbol -> (checksum address, CoinGecko id)
# Verify any address here against Etherscan before trusting it for anything beyond scanning.
TOKEN_CATALOG = {
    "WETH": ("0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2", "weth"),
    "USDC": ("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", "usd-coin"),
    "USDT": ("0xdAC17F958D2ee523a2206206994597C13D831ec7", "tether"),
    "DAI":  ("0x6B175474E89094C44Da98b954EedeAC495271d0F", "dai"),
    "WBTC": ("0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599", "wrapped-bitcoin"),
    "LINK": ("0x514910771AF9Ca656af840dff83E8264EcF986CA", "chainlink"),
    "UNI":  ("0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984", "uniswap"),
    "AAVE": ("0x7Fc66500c84A76Ad7e9c93437bFc5Ac33E2DDaE9", "aave"),
    "MKR":  ("0x9f8F72aA9304c8B593d555F12eF6589cC3A579A2", "maker"),
    "SNX":  ("0xC011a73ee8576Fb46F5E1c5751cA3B9Fe0af2a6F", "havven"),
    "CRV":  ("0xD533a949740bb3306d119CC777fa900bA034cd52", "curve-dao-token"),
    "LDO":  ("0x5A98FcBEA516Cf06857215779Fd812CA3beF1B32", "lido-dao"),
    "COMP": ("0xc00e94Cb662C3520282E6f5717214004A7f26888", "compound-governance-token"),
    "SUSHI": ("0x6B3595068778DD592e39A122f4f5a5cF09C90fE2", "sushi"),
    "1INCH": ("0x111111111117dC0aa78b770fA6A738034120C302", "1inch"),
}

DEX_CATALOG = {
    "UniswapV2": {"router": "0x7a250d5630B4cF539739dF2C5dAcb4c659F2488D",
                  "factory": "0x5C69bEe701ef814a2B6a3EDD4B1652CB9cc5aA6f"},
    "SushiSwap": {"router": "0xd9e1cE17f2641f24aE83637ab66a2cca9C378B9F",
                  "factory": "0xC0AEe478e3658e2610c5F7A4A2E1777cE9e4f2Ac"},
    "PancakeSwapV2": {"router": "0xEfF92A263d31888d860bD50809A8D171709b7b1c",
                       "factory": "0x1097053Fd2ea711dad45caCcc45EfF7548fCB362"},
    "Verse": {"router": "0xB4B0ea46Fe0E9e8EAB4aFb765b527739F2718B00",
              "factory": "0xEE3E9E46E34a27dC755a63e2849C9913Ee1053e0"},
}

# ============================================================
# OUTPUT PATHS — auto-create Documents folder + timestamped files
# ============================================================

def get_output_dir() -> Path:
    """Cross-platform Documents folder resolution. Creates the target
    subfolder if it doesn't exist yet, so the script never fails on a
    missing directory."""
    documents = Path.home() / "Documents"
    try:
        documents.mkdir(parents=True, exist_ok=True)
    except Exception:
        # Fall back to home directory if Documents can't be created for any reason
        documents = Path.home()
    out_dir = documents / "eth_arb_logs"
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir

RUN_TIMESTAMP = datetime.now().strftime("%Y%m%d_%H%M%S")
OUTPUT_DIR = get_output_dir()
CSV_PATH = OUTPUT_DIR / f"opportunities_{RUN_TIMESTAMP}.csv"
LOG_PATH = OUTPUT_DIR / f"run_log_{RUN_TIMESTAMP}.log"

CSV_FIELDS = [
    "timestamp_utc", "block_number", "scan_number",
    "token_in_symbol", "token_out_symbol",
    "dex_buy", "dex_sell",
    "trade_size_token_in", "trade_size_usd",
    "pool_liquidity_buy_usd", "pool_liquidity_sell_usd",
    "gross_profit_token_in", "gross_profit_usd",
    "gas_price_gwei", "gas_units_assumed", "gas_cost_usd",
    "net_profit_usd", "meets_threshold",
]

# ============================================================
# LOGGING SETUP — console + file, so nothing is lost if the terminal closes
# ============================================================

logger = logging.getLogger("arb_logger")
logger.setLevel(logging.INFO)

console_handler = logging.StreamHandler(sys.stdout)
console_handler.setFormatter(logging.Formatter("%(asctime)s | %(message)s", "%H:%M:%S"))
logger.addHandler(console_handler)

file_handler = logging.FileHandler(LOG_PATH, encoding="utf-8")
file_handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
logger.addHandler(file_handler)


def encode_call(contract, fn_name, args=None):
    args = args or []
    if hasattr(contract, "encode_abi"):
        return contract.encode_abi(fn_name, args=args)
    return contract.encodeABI(fn_name=fn_name, args=args)


def safe_checksum(addr, label=""):
    try:
        return Web3.to_checksum_address(addr)
    except Exception as e:
        logger.warning(f"INVALID ADDRESS skipped — {label}: {addr} ({e})")
        return None


# ============================================================
# RPC CONNECTION with automatic reconnect
# ============================================================

def connect_rpc():
    """Tries every candidate RPC in order. Returns a connected Web3 instance
    or None if all fail (caller decides whether to retry or abort)."""
    for url in RPC_CANDIDATES:
        try:
            candidate = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 10}))
            if candidate.is_connected():
                block = candidate.eth.block_number
                logger.info(f"Connected via {url} (block {block})")
                return candidate
        except Exception as e:
            logger.warning(f"RPC failed {url}: {e}")
    return None


w3 = connect_rpc()
if w3 is None:
    logger.error("Could not connect to any Ethereum RPC at startup. Exiting.")
    sys.exit(1)

# ============================================================
# MULTICALL3
# ============================================================

MULTICALL3_ADDRESS = Web3.to_checksum_address("0xcA11bde05977b3631167028862bE2a173976CA11")
MULTICALL3_ABI = [{
    "inputs": [{"components": [
        {"name": "target", "type": "address"},
        {"name": "allowFailure", "type": "bool"},
        {"name": "callData", "type": "bytes"}],
        "name": "calls", "type": "tuple[]"}],
    "name": "aggregate3",
    "outputs": [{"components": [
        {"name": "success", "type": "bool"},
        {"name": "returnData", "type": "bytes"}],
        "name": "returnData", "type": "tuple[]"}],
    "stateMutability": "payable", "type": "function"
}]
CHUNK_SIZE = 300


def get_multicall():
    return w3.eth.contract(address=MULTICALL3_ADDRESS, abi=MULTICALL3_ABI)


def batch_call(encoded_calls, decode_types_list):
    if not encoded_calls:
        return []
    multicall = get_multicall()
    results = []
    for i in range(0, len(encoded_calls), CHUNK_SIZE):
        chunk = encoded_calls[i:i + CHUNK_SIZE]
        chunk_types = decode_types_list[i:i + CHUNK_SIZE]
        call3_struct = [(target, True, data) for target, data in chunk]
        try:
            raw = multicall.functions.aggregate3(call3_struct).call()
        except Exception as e:
            logger.warning(f"multicall chunk failed: {e}")
            results.extend([None] * len(chunk))
            continue
        for (success, ret_data), types in zip(raw, chunk_types):
            if not success or types is None:
                results.append(None)
                continue
            try:
                results.append(abi_decode(types, ret_data))
            except Exception:
                results.append(None)
    return results


# ============================================================
# TOKEN + DEX SETUP (validated, never crashes on a bad address)
# ============================================================

TOKENS = {}
for sym, (addr, _cg_id) in TOKEN_CATALOG.items():
    checked = safe_checksum(addr, f"token {sym}")
    if checked:
        TOKENS[sym] = checked
ADDR_TO_SYMBOL = {v: k for k, v in TOKENS.items()}
logger.info(f"Loaded {len(TOKENS)} validated ERC20 tokens")

ERC20_DECIMALS_ABI = [{"constant": True, "inputs": [], "name": "decimals",
    "outputs": [{"name": "", "type": "uint8"}], "type": "function"}]
decimals_calls = []
for addr in TOKENS.values():
    c = w3.eth.contract(address=addr, abi=ERC20_DECIMALS_ABI)
    decimals_calls.append((addr, encode_call(c, "decimals")))
decimals_results = batch_call(decimals_calls, [["uint8"]] * len(decimals_calls))
TOKEN_DECIMALS = {addr: (res[0] if res else 18) for addr, res in zip(TOKENS.values(), decimals_results)}

DEXES = {}
for name, cfg in DEX_CATALOG.items():
    router = safe_checksum(cfg["router"], f"{name} router")
    factory = safe_checksum(cfg["factory"], f"{name} factory")
    if router and factory:
        DEXES[name] = {"router": router, "factory": factory}
    else:
        logger.warning(f"{name} excluded from this run — invalid address")

logger.info(f"Using {len(DEXES)} validated DEXes: {list(DEXES.keys())}")
if len(DEXES) < 2:
    logger.error("Fewer than 2 valid DEXes — cannot compute cross-DEX arbitrage. Exiting.")
    sys.exit(1)

FACTORY_ABI = [{"constant": True, "inputs": [{"name": "tokenA", "type": "address"},
    {"name": "tokenB", "type": "address"}], "name": "getPair",
    "outputs": [{"name": "pair", "type": "address"}], "type": "function"}]
PAIR_ABI = [{"constant": True, "inputs": [], "name": "getReserves",
    "outputs": [{"name": "reserve0", "type": "uint112"}, {"name": "reserve1", "type": "uint112"},
                {"name": "blockTimestampLast", "type": "uint32"}], "type": "function"},
    {"constant": True, "inputs": [], "name": "token0",
     "outputs": [{"name": "", "type": "address"}], "type": "function"}]
ROUTER_ABI = [{"constant": True, "inputs": [{"name": "amountIn", "type": "uint256"},
    {"name": "path", "type": "address[]"}], "name": "getAmountsOut",
    "outputs": [{"name": "amounts", "type": "uint256[]"}], "type": "function"}]

for cfg in DEXES.values():
    cfg["factory_c"] = w3.eth.contract(address=cfg["factory"], abi=FACTORY_ABI)
    cfg["router_c"] = w3.eth.contract(address=cfg["router"], abi=ROUTER_ABI)


# ============================================================
# PRICING (single CoinGecko call, cached and refreshed periodically —
# not every scan, to avoid rate limits over a 5-hour run)
# ============================================================

USD_PRICE = {}
_last_price_refresh = 0
PRICE_REFRESH_SECONDS = 120  # refresh every 2 minutes; prices don't need 15-second freshness


def refresh_usd_prices(force=False):
    global USD_PRICE, _last_price_refresh
    if not force and (time.time() - _last_price_refresh) < PRICE_REFRESH_SECONDS:
        return
    ids_map = {sym: cg_id for sym, (_, cg_id) in TOKEN_CATALOG.items() if sym in TOKENS}
    ids = ",".join(set(ids_map.values()))
    try:
        resp = requests.get(
            f"https://api.coingecko.com/api/v3/simple/price?ids={ids}&vs_currencies=usd",
            timeout=15,
        )
        if resp.status_code != 200:
            logger.warning(f"CoinGecko HTTP {resp.status_code} — keeping previous prices")
            return
        r = resp.json()
        new_prices = {}
        for sym, cg_id in ids_map.items():
            if cg_id in r and "usd" in r[cg_id]:
                new_prices[TOKENS[sym]] = r[cg_id]["usd"]
        if new_prices:
            USD_PRICE = new_prices
            _last_price_refresh = time.time()
            logger.info(f"Refreshed USD prices for {len(USD_PRICE)} tokens")
        else:
            logger.warning("CoinGecko returned no usable prices — keeping previous set")
    except Exception as e:
        logger.warning(f"Price refresh failed, keeping previous prices: {e}")


refresh_usd_prices(force=True)
if not USD_PRICE:
    logger.error("Could not get any USD prices at startup. Exiting.")
    sys.exit(1)

TOKENS = {sym: addr for sym, addr in TOKENS.items() if addr in USD_PRICE}
logger.info(f"{len(TOKENS)} tokens have live USD pricing — proceeding with these")


# ============================================================
# GAS PRICE
# ============================================================

def get_real_gas_price_gwei():
    try:
        fee_history = w3.eth.fee_history(1, "latest", [50])
        base_fee = fee_history["baseFeePerGas"][-1]
        priority_fee = fee_history["reward"][0][0] if fee_history["reward"] else w3.to_wei(2, "gwei")
        return float(w3.from_wei(base_fee + priority_fee, "gwei"))
    except Exception as e:
        logger.warning(f"fee_history failed, falling back to eth_gasPrice: {e}")
        try:
            return float(w3.from_wei(w3.eth.gas_price, "gwei"))
        except Exception as e2:
            logger.warning(f"eth_gasPrice also failed: {e2}")
            return None


# ============================================================
# CORE SCAN LOGIC
# ============================================================

def get_amounts_out_encoded(router_c, path, amount_in_human, dec_in):
    amount_in_wei = int(amount_in_human * (10 ** dec_in))
    if amount_in_wei <= 0:
        return None
    return encode_call(router_c, "getAmountsOut", [amount_in_wei, path])


def get_all_pair_addresses(token_list):
    unique_pairs = list(itertools.combinations(token_list, 2))
    calls, meta = [], []
    for (sym_a, tok_a), (sym_b, tok_b) in unique_pairs:
        for dex_name, cfg in DEXES.items():
            data = encode_call(cfg["factory_c"], "getPair", [tok_a, tok_b])
            calls.append((cfg["factory"], data))
            meta.append((sym_a, tok_a, sym_b, tok_b, dex_name))
    results = batch_call(calls, [["address"]] * len(calls))
    pair_addresses = {}
    for (sym_a, tok_a, sym_b, tok_b, dex_name), res in zip(meta, results):
        if res and res[0] != "0x0000000000000000000000000000000000000000":
            checked = safe_checksum(res[0], f"pair {sym_a}/{sym_b} on {dex_name}")
            if checked:
                pair_addresses[(sym_a, sym_b, dex_name)] = (checked, tok_a, tok_b)
    return unique_pairs, pair_addresses


def get_all_reserves(pair_addresses):
    calls, meta = [], []
    for key, (pair_addr, tok_a, tok_b) in pair_addresses.items():
        pair_c = w3.eth.contract(address=pair_addr, abi=PAIR_ABI)
        calls.append((pair_addr, encode_call(pair_c, "getReserves")))
        meta.append(("reserves", key, tok_a, tok_b))
        calls.append((pair_addr, encode_call(pair_c, "token0")))
        meta.append(("token0", key, tok_a, tok_b))
    types = [["uint112", "uint112", "uint32"] if kind == "reserves" else ["address"] for kind, *_ in meta]
    results = batch_call(calls, types)

    reserves_raw, token0_raw = {}, {}
    for (kind, key, tok_a, tok_b), res in zip(meta, results):
        if res is None:
            continue
        if kind == "reserves":
            reserves_raw[key] = res
        else:
            token0_raw[key] = res[0]

    pool_data = {}
    for key, (pair_addr, tok_a, tok_b) in pair_addresses.items():
        if key not in reserves_raw or key not in token0_raw:
            continue
        r0, r1, _ = reserves_raw[key]
        t0 = token0_raw[key]
        res_a, res_b = (r0, r1) if t0.lower() == tok_a.lower() else (r1, r0)
        amt_a = res_a / (10 ** TOKEN_DECIMALS[tok_a])
        amt_b = res_b / (10 ** TOKEN_DECIMALS[tok_b])
        liq_usd = amt_a * USD_PRICE.get(tok_a, 0) + amt_b * USD_PRICE.get(tok_b, 0)
        if liq_usd >= MIN_POOL_LIQUIDITY_USD:
            pool_data[key] = (amt_a, amt_b, liq_usd)
    return pool_data


def batch_probe_2hop(pool_data, unique_pairs):
    calls, meta = [], []
    for (sym_a, tok_a), (sym_b, tok_b) in unique_pairs:
        dexes_here = [d for (sa, sb, d) in pool_data if sa == sym_a and sb == sym_b]
        if len(dexes_here) < 2:
            continue
        if tok_a not in USD_PRICE:
            continue
        probe_size = PROBE_SIZE_USD / USD_PRICE[tok_a]
        for dex_buy, dex_sell in itertools.permutations(dexes_here, 2):
            data_buy = get_amounts_out_encoded(DEXES[dex_buy]["router_c"], [tok_a, tok_b], probe_size, TOKEN_DECIMALS[tok_a])
            if data_buy is None:
                continue
            calls.append((DEXES[dex_buy]["router"], data_buy))
            meta.append((sym_a, sym_b, tok_a, tok_b, dex_buy, dex_sell, probe_size))
    leg1_results = batch_call(calls, [["uint256[]"]] * len(calls))

    calls2, meta2 = [], []
    for (sym_a, sym_b, tok_a, tok_b, dex_buy, dex_sell, probe_size), res in zip(meta, leg1_results):
        if res is None:
            continue
        out_amt = res[0][-1] / (10 ** TOKEN_DECIMALS[tok_b])
        data_sell = get_amounts_out_encoded(DEXES[dex_sell]["router_c"], [tok_b, tok_a], out_amt, TOKEN_DECIMALS[tok_b])
        if data_sell is None:
            continue
        calls2.append((DEXES[dex_sell]["router"], data_sell))
        meta2.append((sym_a, sym_b, tok_a, tok_b, dex_buy, dex_sell, probe_size))
    leg2_results = batch_call(calls2, [["uint256[]"]] * len(calls2))

    promising = []
    for (sym_a, sym_b, tok_a, tok_b, dex_buy, dex_sell, probe_size), res in zip(meta2, leg2_results):
        if res is None:
            continue
        back_amt = res[0][-1] / (10 ** TOKEN_DECIMALS[tok_a])
        if back_amt > probe_size:
            promising.append((sym_a, sym_b, tok_a, tok_b, dex_buy, dex_sell))
    return promising


def round_trip_profit_2hop(router_buy, router_sell, token_in, token_out, size):
    dec_in, dec_out = TOKEN_DECIMALS[token_in], TOKEN_DECIMALS[token_out]
    try:
        out = router_buy.functions.getAmountsOut(int(size * 10 ** dec_in), [token_in, token_out]).call()
        out_h = out[-1] / (10 ** dec_out)
        back = router_sell.functions.getAmountsOut(int(out_h * 10 ** dec_out), [token_out, token_in]).call()
        return back[-1] / (10 ** dec_in) - size
    except Exception:
        return None


def find_optimal_size_2hop(router_buy, router_sell, token_in, token_out, high):
    low = high / 10000
    for _ in range(TERNARY_ITERATIONS):
        m1, m2 = low + (high - low) / 3, high - (high - low) / 3
        p1 = round_trip_profit_2hop(router_buy, router_sell, token_in, token_out, m1)
        p2 = round_trip_profit_2hop(router_buy, router_sell, token_in, token_out, m2)
        if p1 is None or p2 is None:
            high = m2 if p1 is None else high
            continue
        low, high = (m1, high) if p1 < p2 else (low, m2)
    size = (low + high) / 2
    return size, round_trip_profit_2hop(router_buy, router_sell, token_in, token_out, size)


# ============================================================
# CSV WRITER — opened once, flushed after every row so a crash
# or power loss never loses more than the current row
# ============================================================

csv_file = open(CSV_PATH, "w", newline="", encoding="utf-8")
csv_writer = csv.DictWriter(csv_file, fieldnames=CSV_FIELDS)
csv_writer.writeheader()
csv_file.flush()


def log_opportunity(row: dict):
    csv_writer.writerow(row)
    csv_file.flush()


# ============================================================
# ONE SCAN CYCLE
# ============================================================

def scan_once(scan_number: int):
    block_number = w3.eth.block_number
    gas_gwei = get_real_gas_price_gwei()
    if gas_gwei is None:
        logger.warning("Skipping this scan — could not determine gas price")
        return 0, 0

    refresh_usd_prices()

    token_list = [(sym, addr) for sym, addr in TOKENS.items() if addr in USD_PRICE]
    unique_pairs, pair_addrs = get_all_pair_addresses(token_list)
    pool_data = get_all_reserves(pair_addrs)
    promising = batch_probe_2hop(pool_data, unique_pairs)

    logged_count = 0
    hits_above_threshold = 0

    for sym_a, sym_b, tok_a, tok_b, dex_buy, dex_sell in promising:
        res_a_buy = pool_data.get((sym_a, sym_b, dex_buy), (0, 0, 0))
        res_a_sell = pool_data.get((sym_a, sym_b, dex_sell), (0, 0, 0))
        cap = min(res_a_buy[0], res_a_sell[0]) * MAX_POOL_FRACTION
        if cap <= 0:
            continue

        size, profit = find_optimal_size_2hop(
            DEXES[dex_buy]["router_c"], DEXES[dex_sell]["router_c"], tok_a, tok_b, cap
        )
        if profit is None or profit <= 0:
            continue

        gross_usd = profit * USD_PRICE[tok_a]
        gas_cost_usd = (FLASHLOAN_GAS_UNITS_2HOP * gas_gwei / 1e9) * USD_PRICE.get(TOKENS.get("WETH"), 0)
        net_usd = gross_usd - gas_cost_usd
        meets_threshold = net_usd >= PROFIT_THRESHOLD_USD

        row = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "block_number": block_number,
            "scan_number": scan_number,
            "token_in_symbol": sym_a,
            "token_out_symbol": sym_b,
            "dex_buy": dex_buy,
            "dex_sell": dex_sell,
            "trade_size_token_in": round(size, 8),
            "trade_size_usd": round(size * USD_PRICE[tok_a], 2),
            "pool_liquidity_buy_usd": round(res_a_buy[2], 2),
            "pool_liquidity_sell_usd": round(res_a_sell[2], 2),
            "gross_profit_token_in": round(profit, 8),
            "gross_profit_usd": round(gross_usd, 2),
            "gas_price_gwei": round(gas_gwei, 2),
            "gas_units_assumed": FLASHLOAN_GAS_UNITS_2HOP,
            "gas_cost_usd": round(gas_cost_usd, 2),
            "net_profit_usd": round(net_usd, 2),
            "meets_threshold": meets_threshold,
        }
        log_opportunity(row)
        logged_count += 1
        if meets_threshold:
            hits_above_threshold += 1
            logger.info(
                f"✅ ABOVE THRESHOLD: {sym_a}/{sym_b} {dex_buy}->{dex_sell} "
                f"net ${net_usd:.2f} (size {size:.4f} {sym_a})"
            )

    return logged_count, hits_above_threshold


# ============================================================
# MAIN RUN LOOP — resilient to transient errors, fixed duration
# ============================================================

def main():
    global w3

    logger.info("=" * 60)
    logger.info("ETH ARBITRAGE OPPORTUNITY LOGGER — STARTING")
    logger.info(f"Run duration: {RUN_DURATION_HOURS} hours")
    logger.info(f"Scan interval: {SCAN_INTERVAL_SECONDS}s")
    logger.info(f"CSV output: {CSV_PATH}")
    logger.info(f"Log output: {LOG_PATH}")
    logger.info(f"Profit threshold: ${PROFIT_THRESHOLD_USD}")
    logger.info("This script is READ-ONLY. No transactions are ever submitted.")
    logger.info("=" * 60)

    start_time = time.time()
    end_time = start_time + RUN_DURATION_HOURS * 3600

    scan_number = 0
    total_logged = 0
    total_hits = 0
    consecutive_failures = 0
    best_net_profit_seen = None

    try:
        while time.time() < end_time:
            scan_number += 1
            scan_start = time.time()

            try:
                logged_count, hits = scan_once(scan_number)
                total_logged += logged_count
                total_hits += hits
                consecutive_failures = 0

            except KeyboardInterrupt:
                raise

            except Exception as e:
                consecutive_failures += 1
                logger.error(
                    f"Scan #{scan_number} failed ({consecutive_failures}/"
                    f"{MAX_CONSECUTIVE_RPC_FAILURES} consecutive): {e}"
                )
                logger.debug(traceback.format_exc())

                if consecutive_failures >= MAX_CONSECUTIVE_RPC_FAILURES:
                    logger.warning("Too many consecutive failures — attempting RPC reconnect")
                    reconnected = connect_rpc()
                    if reconnected is not None:
                        w3 = reconnected
                        consecutive_failures = 0
                        logger.info("Reconnected successfully — resuming")
                    else:
                        logger.error(
                            "Reconnect failed. Waiting 60s before retrying rather than exiting — "
                            "check your VPS network connection if this keeps happening."
                        )
                        time.sleep(60)

            elapsed_total = time.time() - start_time
            remaining = end_time - time.time()

            if scan_number % SUMMARY_EVERY_N_SCANS == 0:
                logger.info(
                    f"--- SUMMARY after {scan_number} scans | "
                    f"{elapsed_total/3600:.2f}h elapsed, {max(remaining,0)/3600:.2f}h remaining | "
                    f"{total_logged} opportunities logged, {total_hits} above threshold ---"
                )

            scan_elapsed = time.time() - scan_start
            sleep_time = max(0, SCAN_INTERVAL_SECONDS - scan_elapsed)
            time.sleep(sleep_time)

    except KeyboardInterrupt:
        logger.warning("Interrupted by user (Ctrl+C) — shutting down cleanly")

    finally:
        csv_file.close()
        elapsed_total = time.time() - start_time
        logger.info("=" * 60)
        logger.info("RUN COMPLETE")
        logger.info(f"Total scans: {scan_number}")
        logger.info(f"Total runtime: {elapsed_total/3600:.2f} hours")
        logger.info(f"Total opportunities logged (any size): {total_logged}")
        logger.info(f"Opportunities above ${PROFIT_THRESHOLD_USD} threshold: {total_hits}")
        logger.info(f"CSV file: {CSV_PATH}")
        logger.info(f"Log file: {LOG_PATH}")
        logger.info("=" * 60)


if __name__ == "__main__":
    main()
