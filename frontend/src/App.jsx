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
    ? `${Number(macdVal) >= 0 ? "+" : ""}${Number(macdVal).toFixed(2)}`
    : "N/A";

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
      adx: tech.adx ? Number(tech.adx).toFixed(1) : "—",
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
      drift_status: mlHealth.drifted ? "DRIFTED" : "HEALTHY",
      probability: Number(mlProb).toFixed(1),
      accuracy: mlHealth.accuracy ? `${(mlHealth.accuracy * 100).toFixed(1)}%` : (ml.inference_mode?.includes("INSTANT") ? "PRE-TRAINED" : "LIVE"),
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
  const [trades, setTrades] = useState(MOCK_TRADES);
  const [selectedTrade, setSelectedTrade] = useState(MOCK_TRADES[0]); // Default inspect Trade #1
  const [candles, setCandles] = useState([]);
  const [portfolio, setPortfolio] = useState(MOCK_PORTFOLIO.indian);
  const [committeeData, setCommitteeData] = useState(MOCK_COMMITTEE_DATA);
  const [activeDebate, setActiveDebate] = useState(MOCK_TRADES[0].debate);
  const [isScanning, setIsScanning] = useState(false);
  const [isScreening, setIsScreening] = useState(false);
  const [screenResults, setScreenResults] = useState({ indian: null, crypto: null });
  const [livePrices, setLivePrices] = useState({});
  const [latency, setLatency] = useState("1.84s");
  const [wsConnected, setWsConnected] = useState(false);

  const wsRef = useRef(null);
  const currentWatchlist = market === "indian" ? MOCK_WATCHLISTS.indian : MOCK_WATCHLISTS.crypto;
  const currency = market === "indian" ? "₹" : "$";

  // Switch default symbol when market changes
  useEffect(() => {
    const list = market === "indian" ? MOCK_WATCHLISTS.indian : MOCK_WATCHLISTS.crypto;
    const savedTop = screenResults[market]?.top_picks?.[0]?.symbol;
    setActiveSymbol(savedTop || list[0].symbol);
    setPortfolio(market === "indian" ? MOCK_PORTFOLIO.indian : MOCK_PORTFOLIO.crypto);

    // Fetch live portfolio & persisted trade ledger from backend
    fetch(`${API_BASE}/api/portfolio?market=${market}`)
      .then(r => r.json())
      .then(data => {
        if (data.available_capital !== undefined) {
          setPortfolio(prev => ({
            ...prev,
            available_capital: data.available_capital,
            daily_pnl: data.daily_pnl,
            open_positions: data.open_positions,
            total_trades: data.total_trades
          }));
        }
      })
      .catch(() => {});

    fetch(`${API_BASE}/api/trades`)
      .then(r => r.json())
      .then(data => {
        if (Array.isArray(data.trades) && data.trades.length > 0) {
          setTrades(() => {
            const liveIds = new Set(data.trades.map(t => t.id));
            return [...data.trades, ...MOCK_TRADES.filter(t => !liveIds.has(t.id))];
          });
        }
      })
      .catch(() => {});
  }, [market]);

  // Generate / Load Candlesticks for activeSymbol
  useEffect(() => {
    fetch(`${API_BASE}/api/ohlcv?symbol=${encodeURIComponent(activeSymbol)}&market=${market}`)
      .then(r => r.json())
      .then(data => {
        if (data.candles && data.candles.length > 0) {
          setCandles(data.candles);
        } else {
          const asset = currentWatchlist.find(a => a.symbol === activeSymbol);
          setCandles(generateCandles(asset ? asset.price : 2900));
        }
      })
      .catch(() => {
        const asset = currentWatchlist.find(a => a.symbol === activeSymbol);
        setCandles(generateCandles(asset ? asset.price : 2900));
      });
  }, [activeSymbol, market]);

  // Shared helper to update all UI zones from a completed /api/scan payload
  const applyScanResult = (data, isCurrentAsset = true) => {
    if (data.trade_record) {
      setTrades(prev => [data.trade_record, ...prev.filter(t => t.id !== data.trade_record.id)]);
    }
    if (data.portfolio) {
      setPortfolio(prev => ({
        ...prev,
        available_capital: data.portfolio.available_capital ?? prev.available_capital,
        daily_pnl: data.portfolio.daily_pnl ?? prev.daily_pnl,
        open_positions: data.portfolio.open_positions ?? prev.open_positions,
        total_trades: data.portfolio.total_trades ?? prev.total_trades,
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
    if (isCurrentAsset) {
      if (data.debate) setActiveDebate(normalizeDebate(data.debate));
      if (data.trade_record) setSelectedTrade(data.trade_record);
      if (data.consensus) setCommitteeData(buildCommitteeData(data));
      if (data.pipeline_time_seconds !== undefined) setLatency(`${data.pipeline_time_seconds}s`);
    }
  };

  // WebSocket Connection for Real-Time Daemon Stream
  useEffect(() => {
    let reconnectTimer;
    const connectWs = () => {
      const socket = new WebSocket(WS_BASE);
      wsRef.current = socket;

      socket.onopen = () => setWsConnected(true);

      socket.onmessage = (event) => {
        try {
          const msg = JSON.parse(event.data);
          if (msg.type === "SCAN_COMPLETED" && msg.data) {
            applyScanResult(msg.data, msg.data.symbol === activeSymbol);
          }
        } catch {
          // ignore
        }
      };

      socket.onclose = () => {
        setWsConnected(false);
        reconnectTimer = setTimeout(connectWs, 5000);
      };

      socket.onerror = () => socket.close();
    };

    connectWs();
    return () => {
      clearTimeout(reconnectTimer);
      if (wsRef.current) wsRef.current.close();
    };
  }, [activeSymbol]);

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
  const handleRunScan = async (symbolToScan = null) => {
    const sym = symbolToScan || activeSymbol;
    setActiveSymbol(sym);
    setIsScanning(true);

    try {
      const res = await fetch(`${API_BASE}/api/scan`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ symbol: sym, market_type: market })
      });
      const data = await res.json();
      applyScanResult(data, true);
    } catch {
      // Keep existing state if backend unreachable
    } finally {
      setIsScanning(false);
    }
  };

  // 3-Step Funnel: Screen all 50 assets in active market (0 Gemini cost) -> Auto-analyze Rank #1
  const handleScanAll = async () => {
    setIsScreening(true);
    try {
      const res = await fetch(`${API_BASE}/api/screen?market=${market}&top_n=5`);
      const data = await res.json();

      setScreenResults(prev => ({ ...prev, [market]: data }));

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

        // Diversified Top-5 Execution: sequentially analyze & size-allocate all Top 5 picks
        setIsScreening(false);
        for (let i = 0; i < picks.length; i++) {
          const sym = picks[i].symbol;
          await handleRunScan(sym);
        }
        return;
      }
    } catch {
      // ignore if offline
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
        mode="PAPER"
      />

      <div className="p-3 sm:p-4 max-w-[1780px] mx-auto w-full flex-1 flex flex-col space-y-3">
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
