import React, { useState, useEffect, useRef } from 'react';
import Header from './components/Header';
import HeroHUD from './components/HeroHUD';
import WatchlistBar from './components/WatchlistBar';
import TopPicksPanel from './components/TopPicksPanel';
import ZoneA_Chart from './components/ZoneA_Chart';
import ZoneB_AgentCommittee from './components/ZoneB_AgentCommittee';
import ZoneC_DebateFeed from './components/ZoneC_DebateFeed';
import ZoneD_TradeLedger from './components/ZoneD_TradeLedger';

import {
  MOCK_WATCHLISTS, MOCK_PORTFOLIO, MOCK_TRADES,
  MOCK_COMMITTEE_DATA, generateCandles
} from './mockData';

const IS_DEMO_MODE = import.meta.env.VITE_DEMO_MODE === "true";
const DEFAULT_INDIAN_WATCHLIST = ["RELIANCE.NS", "TCS.NS", "HDFCBANK.NS", "INFY.NS", "ICICIBANK.NS"].map(
  (symbol) => ({ symbol, market: "NSE", price: 0, change: 0 })
);
const DEFAULT_CRYPTO_WATCHLIST = ["BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT", "BNB/USDT"].map(
  (symbol) => ({ symbol, market: "CRYPTO", price: 0, change: 0 })
);
const EMPTY_PORTFOLIO = {
  available_capital: 0,
  deployed_capital: 0,
  total_equity: 0,
  daily_pnl: 0,
  open_positions: 0,
  total_trades: 0,
  max_daily_loss_pct: 3.0,
};
const EMPTY_COMMITTEE = {
  consensus: { score: 0, action: "HOLD", strength: "IDLE" },
  agent_4_risk: { approved: false, status: "PENDING", details: "Click Scan Asset or Screener to run analysis" },
};
const EMPTY_DEBATE = {
  bull: "Select a trade row or run a scan to inspect Agent 6 Bull thesis.",
  bear: "Select a trade row or run a scan to inspect Agent 6 Bear counter-argument.",
  judge: "No live scan executed yet in this session.",
  model_used: "IDLE",
};

const isDevVite = typeof window !== "undefined" && window.location.port === "5173";
const API_BASE = isDevVite ? "http://localhost:8000" : "";
const WS_BASE = isDevVite
  ? "ws://localhost:8000/ws"
  : `${typeof window !== "undefined" && window.location.protocol === "https:" ? "wss:" : "ws:"}//${typeof window !== "undefined" ? window.location.host : "localhost:8000"}/ws`;

function normalizeDebate(debate) {
  if (!debate) return null;
  return {
    bull: debate.bull || debate.bull_case || "N/A",
    bear: debate.bear || debate.bear_case || "N/A",
    judge: debate.judge || debate.judge_decision || debate.judge_reasoning || "N/A",
    model_used: debate.model_used || null,
  };
}

function buildCommitteeData(data) {
  const tech = data.technical || {};
  const ind = tech.indicators || {};
  const sent = data.sentiment || {};
  const strat = data.strategy || {};
  const fund = data.fundamental || {};
  const fundMetrics = fund.metrics || {};
  const ml = data.ml || {};
  const mlHealth = data.ml_health || {};
  const opt = data.optimizer || {};
  const risk = data.risk || {};
  const consensus = data.consensus || {};

  const macdVal = ind.macd_histogram ?? ind.macd;
  const macdFormatted = macdVal !== undefined && macdVal !== null
    ? `${Number(macdVal) >= 0 ? "+" : ""}${Number(macdVal).toFixed(Math.abs(Number(macdVal)) < 0.1 ? 4 : 2)}`
    : "N/A";

  const adxRaw = ind.adx_14 ?? tech.adx;
  const adxFormatted = adxRaw !== undefined && adxRaw !== null ? Number(adxRaw).toFixed(1) : "—";

  const mlProb = ml.prob_bull !== undefined && ml.prob_bear !== undefined
    ? Math.max(ml.prob_bull, ml.prob_bear) * 100
    : (ml.confidence || 0) * 100;

  return {
    consensus: {
      score: consensus.score ?? 0,
      action: consensus.action || "HOLD",
      strength: consensus.strength || "WEAK",
    },
    agent_4_risk: {
      approved: risk.approved === true,
      status: risk.approved ? "APPROVED" : "VETOED",
      details: risk.approved
        ? `Qty ${risk.position_size} · R:R 1:${risk.risk_reward_ratio || "2.0"}`
        : (risk.veto_reasons?.[0] || "Blocked by Risk Guardian"),
    },
    agent_1_technical: {
      regime: tech.trend || "SIDEWAYS",
      rsi: ind.rsi_14 ?? 50,
      macd: macdFormatted,
      adx: adxFormatted,
    },
    agent_2_sentiment: {
      label: sent.sentiment_label || "NEUTRAL",
      sentiment_index: Math.round(sent.sentiment_score ?? 50),
      live_sources: sent.sources_polled ? `${sent.live_sources || 0}/${sent.sources_polled} live` : "0 live",
    },
    agent_3_strategy: {
      triggered_count: strat.strategies_triggered ?? 0,
      top_pattern: strat.strategy || strat.action || "CONFLUENCE",
      score: strat.confidence ?? 0,
    },
    agent_5_fundamental: {
      label: fund.label || "N/A",
      pe_ratio: fundMetrics.pe_ratio ? Number(fundMetrics.pe_ratio).toFixed(1) : "—",
      de_ratio: fundMetrics.debt_to_equity ? Number(fundMetrics.debt_to_equity).toFixed(2) : "—",
      growth: fundMetrics.revenue_growth ? `${(fundMetrics.revenue_growth * 100).toFixed(1)}%` : "—",
    },
    agent_7_ml: {
      drift_status: mlHealth.status || (mlHealth.is_drifted ? "DRIFTED" : "HEALTHY"),
      probability: Number(mlProb).toFixed(1),
      accuracy: mlHealth.accuracy !== null && mlHealth.accuracy !== undefined
        ? `${(mlHealth.accuracy * 100).toFixed(1)}%`
        : (ml.inference_mode?.includes("INSTANT") ? "PRE-TRAINED" : "LIVE"),
    },
    agent_8_optimizer: {
      win_rate: opt.active_alpha_strategies !== undefined ? `${opt.active_alpha_strategies} Active` : "Active",
      pruned: opt.pruned ?? 0,
    },
  };
}

export default function App() {
  const [market, setMarket] = useState("indian"); // "indian" | "crypto"
  const [activeSymbol, setActiveSymbol] = useState("RELIANCE.NS");
  const [watchlists, setWatchlists] = useState(
    IS_DEMO_MODE ? MOCK_WATCHLISTS : { indian: DEFAULT_INDIAN_WATCHLIST, crypto: DEFAULT_CRYPTO_WATCHLIST }
  );
  const [trades, setTrades] = useState(IS_DEMO_MODE ? MOCK_TRADES : []);
  const [selectedTrade, setSelectedTrade] = useState(IS_DEMO_MODE ? MOCK_TRADES[0] : null);
  const [candles, setCandles] = useState([]);
  const [portfolio, setPortfolio] = useState(IS_DEMO_MODE ? MOCK_PORTFOLIO.indian : EMPTY_PORTFOLIO);
  const [committeeData, setCommitteeData] = useState(IS_DEMO_MODE ? MOCK_COMMITTEE_DATA : EMPTY_COMMITTEE);
  const [activeDebate, setActiveDebate] = useState(IS_DEMO_MODE ? MOCK_TRADES[0].debate : EMPTY_DEBATE);
  const [isScanning, setIsScanning] = useState(false);
  const [isScreening, setIsScreening] = useState(false);
  const [screenResults, setScreenResults] = useState({ indian: null, crypto: null });
  const [livePrices, setLivePrices] = useState({});
  const [latency, setLatency] = useState("—");
  const [wsConnected, setWsConnected] = useState(false);
  const [executionMode, setExecutionMode] = useState("PAPER");
  const [errorBanner, setErrorBanner] = useState(null);

  const wsRef = useRef(null);
  const activeSymbolRef = useRef(activeSymbol);
  const marketRef = useRef(market);
  activeSymbolRef.current = activeSymbol;
  marketRef.current = market;

  const currentWatchlist = market === "indian" ? watchlists.indian : watchlists.crypto;
  const currency = market === "indian" ? "₹" : "$";

  // Load execution mode and configured watchlists once on mount
  useEffect(() => {
    fetch(`${API_BASE}/api/health`)
      .then(r => (r.ok ? r.json() : null))
      .then(data => {
        if (data?.mode) setExecutionMode(data.mode);
      })
      .catch(() => {});

    fetch(`${API_BASE}/api/watchlists`)
      .then(r => (r.ok ? r.json() : null))
      .then(data => {
        if (data?.indian?.length && data?.crypto?.length) {
          setWatchlists({
            indian: data.indian.map(symbol => ({ symbol, market: "NSE", price: 0, change: 0 })),
            crypto: data.crypto.map(symbol => ({ symbol, market: "CRYPTO", price: 0, change: 0 })),
          });
        }
      })
      .catch(() => {});
  }, []);

  // Switch default symbol when market changes
  useEffect(() => {
    const list = market === "indian" ? watchlists.indian : watchlists.crypto;
    const savedTop = screenResults[market]?.top_picks?.[0]?.symbol;
    setActiveSymbol(savedTop || list[0]?.symbol || (market === "indian" ? "RELIANCE.NS" : "BTC/USDT"));
    setSelectedTrade(IS_DEMO_MODE ? MOCK_TRADES[0] : null);
    setActiveDebate(IS_DEMO_MODE ? MOCK_TRADES[0].debate : EMPTY_DEBATE);
    if (IS_DEMO_MODE) {
      setPortfolio(market === "indian" ? MOCK_PORTFOLIO.indian : MOCK_PORTFOLIO.crypto);
    } else {
      setPortfolio(EMPTY_PORTFOLIO);
    }
    setErrorBanner(null);

    const refreshLiveData = () => {
      fetch(`${API_BASE}/api/portfolio?market=${market}`)
        .then(r => {
          if (!r.ok) throw new Error(`HTTP ${r.status}`);
          return r.json();
        })
        .then(data => {
          if (data && data.available_capital !== undefined) {
            setPortfolio(prev => ({
              ...prev,
              available_capital: data.available_capital,
              deployed_capital: data.deployed_capital ?? prev.deployed_capital ?? 0,
              total_equity: data.total_equity ?? data.available_capital,
              daily_pnl: data.daily_pnl,
              open_positions: data.open_positions,
              total_trades: data.total_trades,
              max_daily_loss_pct: data.max_daily_loss_pct ?? prev.max_daily_loss_pct ?? 3.0,
            }));
          }
        })
        .catch(() => {
          if (!IS_DEMO_MODE) {
            setErrorBanner("Live portfolio endpoint unavailable — verify backend / Supabase connection.");
          }
        });

      fetch(`${API_BASE}/api/trades?market=${market}`)
        .then(r => {
          if (!r.ok) throw new Error(`HTTP ${r.status}`);
          return r.json();
        })
        .then(data => {
          if (!data || !Array.isArray(data.trades)) return;
          if (IS_DEMO_MODE && data.source !== "supabase" && data.trades.length === 0) {
            setTrades(MOCK_TRADES);
          } else {
            setTrades(data.trades);
          }
        })
        .catch(() => {
          if (!IS_DEMO_MODE) {
            setTrades([]);
          }
        });
    };

    refreshLiveData();
    const pollTimer = setInterval(refreshLiveData, 15000);
    return () => clearInterval(pollTimer);
  }, [market]);

  // Generate / Load Candlesticks for activeSymbol
  useEffect(() => {
    if ((market === "crypto" && activeSymbol.endsWith(".NS")) || (market === "indian" && activeSymbol.includes("/"))) {
      return;
    }
    const controller = new AbortController();
    fetch(`${API_BASE}/api/ohlcv?symbol=${encodeURIComponent(activeSymbol)}&market=${market}`, { signal: controller.signal })
      .then(r => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        return r.json();
      })
      .then(data => {
        if (data?.candles && data.candles.length > 0) {
          setCandles(data.candles);
          const last = data.candles[data.candles.length - 1];
          const prev = data.candles.length >= 2 ? data.candles[data.candles.length - 2] : last;
          const pctChange = prev.close > 0 ? ((last.close - prev.close) / prev.close) * 100 : 0;
          setLivePrices(curr => ({
            ...curr,
            [activeSymbol]: {
              price: curr[activeSymbol]?.price || last.close,
              change: curr[activeSymbol]?.change ?? pctChange,
            },
          }));
        } else if (IS_DEMO_MODE) {
          const asset = currentWatchlist.find(a => a.symbol === activeSymbol);
          setCandles(generateCandles(asset ? asset.price : 2900));
        } else {
          setCandles([]);
        }
      })
      .catch((err) => {
        if (err?.name === "AbortError") return;
        if (IS_DEMO_MODE) {
          const asset = currentWatchlist.find(a => a.symbol === activeSymbol);
          setCandles(generateCandles(asset ? asset.price : 2900));
        } else {
          setCandles([]);
          setErrorBanner(`Failed loading live OHLCV candles for ${activeSymbol}`);
        }
      });
    return () => controller.abort();
  }, [activeSymbol, market]);

  // Shared helper to update all UI zones from a completed /api/scan payload
  const applyScanResult = (data, isCurrentAsset = true) => {
    if (!data || typeof data !== "object") return;
    const sameMarket = !data.market || data.market === marketRef.current;

    if (data.trade_record) {
      setTrades(prev => [data.trade_record, ...prev.filter(t => t.id !== data.trade_record.id)]);
    }
    if (data.portfolio && sameMarket) {
      setPortfolio(prev => ({
        ...prev,
        available_capital: data.portfolio.available_capital ?? prev.available_capital,
        deployed_capital: data.portfolio.deployed_capital ?? prev.deployed_capital ?? 0,
        total_equity: data.portfolio.total_equity ?? data.portfolio.available_capital ?? prev.total_equity,
        daily_pnl: data.portfolio.daily_pnl ?? prev.daily_pnl,
        open_positions: data.portfolio.open_positions ?? prev.open_positions,
        total_trades: data.portfolio.total_trades ?? prev.total_trades,
        max_daily_loss_pct: data.portfolio.max_daily_loss_pct ?? prev.max_daily_loss_pct ?? 3.0,
      }));
    }
    if (data.price > 0 && data.symbol) {
      setLivePrices(prev => ({
        ...prev,
        [data.symbol]: {
          price: data.price,
          change: prev[data.symbol]?.change,
        },
      }));
    }
    if (isCurrentAsset && sameMarket) {
      if (data.debate) setActiveDebate(normalizeDebate(data.debate));
      if (data.trade_record) setSelectedTrade(data.trade_record);
      if (data.consensus) setCommitteeData(buildCommitteeData(data));
      if (data.pipeline_time_seconds !== undefined) setLatency(`${data.pipeline_time_seconds}s`);
    }
  };

  // WebSocket Connection for Real-Time Daemon Stream (connect once on mount)
  useEffect(() => {
    let reconnectTimer;
    let disposed = false;
    const connectWs = () => {
      if (disposed) return;
      const socket = new WebSocket(WS_BASE);
      wsRef.current = socket;

      socket.onopen = () => setWsConnected(true);

      socket.onmessage = (event) => {
        try {
          const msg = JSON.parse(event.data);
          if (msg.type === "SCAN_COMPLETED" && msg.data) {
            applyScanResult(msg.data, msg.data.symbol === activeSymbolRef.current);
          }
        } catch {
          // ignore
        }
      };

      socket.onclose = () => {
        setWsConnected(false);
        if (!disposed) {
          reconnectTimer = setTimeout(connectWs, 5000);
        }
      };

      socket.onerror = () => socket.close();
    };

    connectWs();
    return () => {
      disposed = true;
      clearTimeout(reconnectTimer);
      if (wsRef.current) wsRef.current.close();
    };
  }, []);

  // Handle Trade Click from Zone D
  const handleSelectTrade = (trade) => {
    setSelectedTrade(trade);
    setActiveSymbol(trade.symbol);
    if (trade.market === "CRYPTO" && market !== "crypto") {
      setMarket("crypto");
    } else if (trade.market === "NSE" && market !== "indian") {
      setMarket("indian");
    }
    if (trade.debate) {
      setActiveDebate(normalizeDebate(trade.debate));
    }
  };

  const handleClearSelectedTrade = () => {
    setSelectedTrade(null);
  };

  // Run Full 8-Agent + Gemini Analysis on a single asset
  const handleRunScan = async (symbolToScan = null, marketOverride = null) => {
    const sym = symbolToScan || activeSymbolRef.current;
    const targetMarket = marketOverride || marketRef.current;
    setActiveSymbol(sym);
    setIsScanning(true);
    setErrorBanner(null);

    try {
      const executeScanFetch = async (pinValue) => {
        const headers = { "Content-Type": "application/json" };
        if (pinValue) headers["X-Dashboard-Pin"] = pinValue;
        return fetch(`${API_BASE}/api/scan`, {
          method: "POST",
          headers,
          body: JSON.stringify({ symbol: sym, market_type: targetMarket }),
        });
      };

      const savedPin = typeof window !== "undefined" ? window.sessionStorage.getItem("dashboard_pin") || "" : "";
      let res = await executeScanFetch(savedPin);
      if (res.status === 401 && typeof window !== "undefined") {
        const entered = window.prompt("Enter Dashboard PIN to authorize live scan:") || "";
        if (entered.trim()) {
          window.sessionStorage.setItem("dashboard_pin", entered.trim());
          res = await executeScanFetch(entered.trim());
        }
      }
      const data = await res.json();
      if (!res.ok) {
        if (res.status === 401 && typeof window !== "undefined") {
          window.sessionStorage.removeItem("dashboard_pin");
        }
        setErrorBanner(data?.detail || `Scan failed for ${sym} (${res.status})`);
        return;
      }
      applyScanResult(data, true);
    } catch {
      setErrorBanner(`Backend unreachable while scanning ${sym}`);
    } finally {
      setIsScanning(false);
    }
  };

  // 3-Step Funnel: Screen all 50 assets in active market (0 Gemini cost) -> Sequentially analyze Top 5
  const handleScanAll = async () => {
    const targetMarket = marketRef.current;
    setIsScreening(true);
    setErrorBanner(null);
    try {
      const res = await fetch(`${API_BASE}/api/screen?market=${targetMarket}&top_n=5`);
      const data = await res.json();
      if (!res.ok) {
        setErrorBanner(data?.detail || `Screener failed (${res.status})`);
        return;
      }

      setScreenResults(prev => ({ ...prev, [targetMarket]: data }));

      const picks = data.top_picks || [];
      if (picks.length > 0) {
        const priceUpdates = {};
        picks.forEach(p => {
          priceUpdates[p.symbol] = {
            price: p.latest_price,
            change: p.signed_move_pct,
          };
        });
        setLivePrices(prev => ({ ...prev, ...priceUpdates }));

        setIsScreening(false);
        for (let i = 0; i < picks.length; i++) {
          const sym = picks[i].symbol;
          await handleRunScan(sym, targetMarket);
        }
        return;
      }
    } catch {
      setErrorBanner("Screener network request failed. Check backend connectivity.");
    } finally {
      setIsScreening(false);
    }
  };

  const baseAsset = currentWatchlist.find(a => a.symbol === activeSymbol) || {
    symbol: activeSymbol,
    market: market === "indian" ? "NSE" : "CRYPTO",
    price: 0,
    change: 0,
  };
  const liveOverride = livePrices[activeSymbol];
  const activeAsset = liveOverride
    ? {
        ...baseAsset,
        price: liveOverride.price ?? baseAsset.price,
        change: liveOverride.change ?? baseAsset.change,
      }
    : baseAsset;

  return (
    <div className="min-h-screen bg-[#080810] text-[#e2e8f0] flex flex-col selection:bg-purple-900 selection:text-white">
      {/* ── TOP NAVIGATION BAR ── */}
      <Header
        market={market}
        setMarket={setMarket}
        wsConnected={wsConnected}
        mode={executionMode}
      />

      <div className="p-3 sm:p-4 max-w-[1780px] mx-auto w-full flex-1 flex flex-col space-y-3">
        {errorBanner && (
          <div className="bg-rose-950/60 border border-rose-500/50 text-rose-300 font-mono text-xs px-3.5 py-2 rounded-lg flex items-center justify-between">
            <span>⚠️ {errorBanner}</span>
            <button onClick={() => setErrorBanner(null)} className="text-rose-200 hover:text-white ml-4">✕</button>
          </div>
        )}
        {/* ── TOP HUD (Capital, PnL, Positions, 6% Drawdown Ceiling) ── */}
        <HeroHUD portfolio={portfolio} currency={currency} />

        {/* ── WATCHLIST STRIP, TICKER SEARCH & 50-ASSET FUNNEL BUTTON ── */}
        <WatchlistBar
          watchlist={currentWatchlist.map(a => a.symbol)}
          activeSymbol={activeSymbol}
          onSelectSymbol={(sym) => {
            setActiveSymbol(sym);
            handleClearSelectedTrade();
          }}
          onScan={handleRunScan}
          onScanAll={handleScanAll}
          isScanning={isScanning}
          isScreening={isScreening}
          market={market}
        />

        {/* ── TOP 5 HIGH-POTENTIAL PICKS + MACRO NEWS PULSE ── */}
        <TopPicksPanel
          screenResult={screenResults[market]}
          activeSymbol={activeSymbol}
          onSelectAndAnalyze={(sym) => handleRunScan(sym)}
          isScanning={isScanning}
          isScreening={isScreening}
          market={market}
          currency={currency}
        />

        {/* ── 4-ZONE BENTO GRID (12 COLUMNS) ── */}
        <div className="flex-1 flex flex-col space-y-3">
          {/* TOP ROW: Zone A (8 Cols) + Zone B (4 Cols) */}
          <div className="grid grid-cols-1 lg:grid-cols-12 gap-3 min-h-[460px]">
            {/* Zone A: Interactive Trade Position Chart (8 Cols) */}
            <div className="lg:col-span-8 h-full">
              <ZoneA_Chart
                candles={candles}
                activeAsset={activeAsset}
                selectedTrade={selectedTrade}
                onClearSelectedTrade={handleClearSelectedTrade}
                market={activeAsset?.market || (market === "indian" ? "NSE" : "CRYPTO")}
                currency={currency}
                latency={latency}
              />
            </div>

            {/* Zone B: The 8-Agent Committee HUD (4 Cols) */}
            <div className="lg:col-span-4 h-full">
              <ZoneB_AgentCommittee committeeData={committeeData} />
            </div>
          </div>

          {/* BOTTOM ROW: Zone C (5 Cols) + Zone D (7 Cols) */}
          <div className="grid grid-cols-1 lg:grid-cols-12 gap-3 min-h-[380px]">
            {/* Zone C: Adversarial LLM Bull vs Bear & Position Chat Feed (5 Cols) */}
            <div className="lg:col-span-5 h-full">
              <ZoneC_DebateFeed
                debate={activeDebate}
                tradeContext={selectedTrade}
                fallbackMode={false}
              />
            </div>

            {/* Zone D: Ultra-Fast Past Trade & Audit Tape (7 Cols) */}
            <div className="lg:col-span-7 h-full">
              <ZoneD_TradeLedger
                trades={trades}
                selectedTradeId={selectedTrade?.id}
                onSelectTrade={handleSelectTrade}
                currency={currency}
              />
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
