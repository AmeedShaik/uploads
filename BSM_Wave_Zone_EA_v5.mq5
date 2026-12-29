//+------------------------------------------------------------------+
//|                                         BSM_Wave_Zone_EA_v5.mq5  |
//|   Self-Contained O(1) Fast BSM Wave EA + Visual-Only Zones       |
//|   Pullback Filter (Confirm Bars + Signal Cross) | Prop Firm Mode |
//+------------------------------------------------------------------+
#property copyright "BSM_Wave_Zone_EA_v5"
#property version   "5.00"
#property strict

#include <Trade\Trade.mqh>

//--- 1. BSM Wave Indicator & Pullback Filter (Gold M1 Defaults: 90, 1300, 2.0)
input group "=== 1. BSM Wave & Pullback Filter Settings ==="
input int      InpBsmFastLen         = 90;          // BSM Fast Length
input int      InpBsmSlowLen         = 1300;        // BSM Slow Length
input double   InpBsmSmooth          = 2.0;         // BSM Smoothing Factor (0.1..20.0)
input bool     InpBsmNormalizeATR    = true;        // Auto-Scale Wave to ~[-40, +40]
input double   InpBsmScaleMult       = 12.0;        // BSM Scale Multiplier (12.0 = ~[-40, +40])
input double   InpBsmFlatFilter      = 0.05;        // Flat-Market Filter (Min Slope, 0=Off)
input int      InpConfirmBars        = 2;           // Pullback Filter: Color Hold Bars (1..5)
input bool     InpRequireSignalCross = true;        // Pullback Filter: Wave Must Cross Signal Line
input bool     InpUseZoneLevels      = true;        // Enforce BUY/SELL Zone Levels (false = Trade All Flips)
input double   InpBuyZoneLevel       = 0.0;         // BUY Zone Level (-100.0 to 0.0)
input double   InpSellZoneLevel      = 0.0;         // SELL Zone Level (0.0 to +100.0)
input bool     InpRequireColorFlip   = true;        // Require Red->Green (BUY) / Green->Red (SELL) Flip

//--- 2. Position Sizing & Optional SL/TP
input group "=== 2. Lot Size & Optional SL/TP ==="
input double   InpFixedLot           = 0.01;        // Fixed Lot Size
input int      InpStopLossPts        = 0;           // Optional Stop Loss in Points (0 = Disabled)
input int      InpTakeProfitPts      = 0;           // Optional Take Profit in Points (0 = Opposite Signal Exit)

//--- 3. Prop Firm Daily Mode & Manual Trade Tracking
input group "=== 3. Prop Firm Daily Rules & Manual Tracking ==="
input bool     InpPropFirmDailyAlt   = true;        // Prop Firm Mode: 1 Day BUY, Next Day SELL (Retry on SL)
input double   InpMaxDailyLoss       = 0.0;         // Max Daily Loss in Account Currency (0 = Disabled)
input double   InpDailyProfitTgt     = 0.0;         // Daily Profit Target in Account Currency (0 = Disabled)
input bool     InpStopAfterTPHit     = true;        // Stop for Today After Profitable Close / TP / Target
input bool     InpTrackManualTrades  = true;        // Track Manual Trades (Magic 0) in Daily Limits
input bool     InpCloseManualOnLim   = true;        // Close Manual Trades on Daily Limit / Target Hit
input bool     InpShowManualPanel    = true;        // Show On-Chart Manual BUY / SELL / CLOSE Buttons

//--- 4. Visual-Only Premium / Discount Zones (NO Trade Entries)
input group "=== 4. Visual-Only Premium / Discount Zones ==="
input bool     InpShowZones          = true;        // Draw Premium / Equilibrium / Discount Zones (Visual Only)
input int      InpSwingLookback      = 250;         // Swing Lookback (Closed Bars, 20..5000)
input double   InpZoneWidthPct       = 3.0;         // Zone Width (% of Swing Range)
input color    InpPremiumColor       = clrLightPink;// Premium (Red) Zone Color
input color    InpEqColor            = clrLightGray;// Equilibrium Zone Color
input color    InpDiscountColor      = clrPaleGreen;// Discount (Green) Zone Color

//--- 5. Broker Time Filter & Notifications
input group "=== 5. Broker Time Filter & Notifications ==="
input bool     InpUseTimeFilter      = false;       // Enable Broker Server Time Filter
input int      InpStartHour          = 8;           // Start Hour (Broker Server Time, 0..23)
input int      InpStartMinute        = 0;           // Start Minute (0..59)
input int      InpEndHour            = 20;          // End Hour (Broker Server Time, 0..23)
input int      InpEndMinute          = 0;           // End Minute (0..59)
input bool     InpEnablePush         = true;        // Send Mobile Push Notifications
input bool     InpEnableAlerts       = false;       // Popup Alerts in MT5 Terminal

//--- 6. Execution
input group "=== 6. Execution Settings ==="
input ulong    InpMagicNumber        = 253329;      // EA Magic Number
input int      InpSlippagePts        = 30;          // Max Slippage (Points)
input int      InpMaxSpreadPts       = 0;           // Max Spread in Points (0 = Disabled)
input string   InpTradeComment       = "BSM_Wave_v5";// Order Comment

//--- Globals (Incremental O(1) State)
CTrade   g_trade;
int      g_fastHandle       = INVALID_HANDLE;
int      g_slowHandle       = INVALID_HANDLE;
int      g_atrHandle        = INVALID_HANDLE;
datetime g_lastBarTime      = 0;
datetime g_waveLastCalcBar  = 0;
int      g_lastSignalDir    = 0;     // +1 = last was BUY, -1 = last was SELL
int      g_nextAllowedDir   = 0;     // Prop Firm daily alternation: 0 = any, +1 = BUY only, -1 = SELL only
int      g_curDayKey        = 0;
double   g_dayStartEquity   = 0.0;
bool     g_haltedToday      = false;
string   g_haltReason       = "";
string   g_lastTradeReason  = "Waiting for BSM Wave setup...";

//--- Incremental O(1) Wave State (Closed Bars)
bool     g_waveInitialized  = false;
double   g_absEma           = 0.0;
double   g_waveHist[];
double   g_sigHist[];
int      g_colHist[];

//+------------------------------------------------------------------+
//| Helpers                                                          |
//+------------------------------------------------------------------+
ENUM_ORDER_TYPE_FILLING GetBestFillingMode(const string sym)
{
   long mode = SymbolInfoInteger(sym, SYMBOL_FILLING_MODE);
   if((mode & SYMBOL_FILLING_FOK) != 0) return ORDER_FILLING_FOK;
   if((mode & SYMBOL_FILLING_IOC) != 0) return ORDER_FILLING_IOC;
   return ORDER_FILLING_RETURN;
}

double NormalizeLot(const string sym, double lot)
{
   double minLot  = SymbolInfoDouble(sym, SYMBOL_VOLUME_MIN);
   double maxLot  = SymbolInfoDouble(sym, SYMBOL_VOLUME_MAX);
   double stepLot = SymbolInfoDouble(sym, SYMBOL_VOLUME_STEP);
   if(stepLot <= 0.0) stepLot = 0.01;
   if(lot < minLot) lot = minLot;
   if(lot > maxLot) lot = maxLot;
   lot = MathFloor((lot + 1e-12) / stepLot) * stepLot;
   if(lot < minLot) lot = minLot;
   int d = (int)MathRound(-MathLog10(stepLot));
   if(d < 0) d = 2;
   return NormalizeDouble(lot, d);
}

int GetBrokerDayKey()
{
   MqlDateTime dt;
   TimeToStruct(TimeCurrent(), dt);
   return dt.year * 10000 + dt.mon * 100 + dt.day;
}

bool IsWithinBrokerTimeWindow()
{
   if(!InpUseTimeFilter) return true;
   MqlDateTime dt;
   TimeToStruct(TimeCurrent(), dt);
   int curMin   = dt.hour * 60 + dt.min;
   int startMin = InpStartHour * 60 + InpStartMinute;
   int endMin   = InpEndHour * 60 + InpEndMinute;
   if(startMin <= endMin)
      return (curMin >= startMin && curMin < endMin);
   return (curMin >= startMin || curMin < endMin);
}

void NotifyUser(const string msg)
{
   Print("[BSM_Wave_v5] ", msg);
   if(InpEnablePush)
      SendNotification(msg);
   if(InpEnableAlerts)
      Alert(msg);
}

//+------------------------------------------------------------------+
//| Position Helpers                                                 |
//+------------------------------------------------------------------+
int GetOpenEAPositionDir()
{
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong tk = PositionGetTicket(i);
      if(tk == 0 || !PositionSelectByTicket(tk)) continue;
      if(PositionGetString(POSITION_SYMBOL) != _Symbol) continue;
      if((ulong)PositionGetInteger(POSITION_MAGIC) != InpMagicNumber) continue;
      return (PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY) ? 1 : -1;
   }
   return 0;
}

int CountManualPositions()
{
   int cnt = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong tk = PositionGetTicket(i);
      if(tk == 0 || !PositionSelectByTicket(tk)) continue;
      if(PositionGetString(POSITION_SYMBOL) != _Symbol) continue;
      if((ulong)PositionGetInteger(POSITION_MAGIC) == 0) cnt++;
   }
   return cnt;
}

bool ClosePositionsByDirEx(const int dirToClose, const string reason, const bool includeManual,
                           int &closedCount, double &closedNetProfit)
{
   bool allOk = true;
   closedCount     = 0;
   closedNetProfit = 0.0;

   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong tk = PositionGetTicket(i);
      if(tk == 0 || !PositionSelectByTicket(tk)) continue;
      if(PositionGetString(POSITION_SYMBOL) != _Symbol) continue;

      ulong magic = (ulong)PositionGetInteger(POSITION_MAGIC);
      bool isEA     = (magic == InpMagicNumber);
      bool isManual = (includeManual && magic == 0);
      if(!isEA && !isManual) continue;

      int pDir = (PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY) ? 1 : -1;
      if(dirToClose != 0 && pDir != dirToClose) continue;

      double netPnl = PositionGetDouble(POSITION_PROFIT) + PositionGetDouble(POSITION_SWAP);
      if(!g_trade.PositionClose(tk))
      {
         PrintFormat("[BSM_Wave_v5] Close failed #%I64u (%s): ret=%d", tk, reason, g_trade.ResultRetcode());
         allOk = false;
      }
      else
      {
         closedCount++;
         closedNetProfit += netPnl;
      }
   }
   return allOk;
}

bool ClosePositionsByDir(const int dirToClose, const string reason, const bool includeManual = false)
{
   int cnt = 0;
   double pnl = 0.0;
   return ClosePositionsByDirEx(dirToClose, reason, includeManual, cnt, pnl);
}

//+------------------------------------------------------------------+
//| Open Market Order (EA or Manual Panel)                           |
//+------------------------------------------------------------------+
bool OpenTrade(const int dir, const bool isManualBtn)
{
   if(g_haltedToday || !IsWithinBrokerTimeWindow())
      return false;
   if(InpMaxSpreadPts > 0 && (int)SymbolInfoInteger(_Symbol, SYMBOL_SPREAD) > InpMaxSpreadPts)
      return false;

   double ask = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
   double bid = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   if(ask <= 0.0 || bid <= 0.0) return false;

   int    digits  = (int)SymbolInfoInteger(_Symbol, SYMBOL_DIGITS);
   double pt      = SymbolInfoDouble(_Symbol, SYMBOL_POINT);
   int    stopLvl = (int)SymbolInfoInteger(_Symbol, SYMBOL_TRADE_STOPS_LEVEL);
   double minDist = (stopLvl + 2) * pt;

   double entryPx = (dir == 1) ? ask : bid;
   double slPx = 0.0, tpPx = 0.0;

   if(InpStopLossPts > 0)
   {
      double slDist = MathMax(InpStopLossPts * pt, minDist);
      slPx = NormalizeDouble((dir == 1) ? (entryPx - slDist) : (entryPx + slDist), digits);
   }
   if(InpTakeProfitPts > 0)
   {
      double tpDist = MathMax(InpTakeProfitPts * pt, minDist);
      tpPx = NormalizeDouble((dir == 1) ? (entryPx + tpDist) : (entryPx - tpDist), digits);
   }

   double lot = NormalizeLot(_Symbol, InpFixedLot);
   g_trade.SetExpertMagicNumber(isManualBtn ? 0 : InpMagicNumber);
   string cmt = isManualBtn ? (InpTradeComment + "_Manual") : InpTradeComment;

   bool ok = (dir == 1)
             ? g_trade.Buy(lot, _Symbol, 0.0, slPx, tpPx, cmt)
             : g_trade.Sell(lot, _Symbol, 0.0, slPx, tpPx, cmt);

   g_trade.SetExpertMagicNumber(InpMagicNumber);

   if(ok)
   {
      string tag = isManualBtn ? "MANUAL " : "BSM ";
      string dirStr = (dir == 1) ? (tag + "BUY") : (tag + "SELL");
      NotifyUser(StringFormat("%s %s %s %.2f lots @ %.*f", _Symbol, EnumToString(_Period), dirStr, lot, digits, entryPx));
   }
   return ok;
}

//+------------------------------------------------------------------+
//| Check Daily Loss / Daily Profit Target                           |
//+------------------------------------------------------------------+
void UpdateDailyLimits()
{
   int today = GetBrokerDayKey();
   if(today != g_curDayKey)
   {
      g_curDayKey      = today;
      g_dayStartEquity = AccountInfoDouble(ACCOUNT_EQUITY);
      g_haltedToday    = false;
      g_haltReason     = "";
   }

   if(g_haltedToday) return;

   double eq     = AccountInfoDouble(ACCOUNT_EQUITY);
   double dayPnL = eq - g_dayStartEquity;
   bool   closeMan = (InpTrackManualTrades && InpCloseManualOnLim);

   if(InpMaxDailyLoss > 0.0 && dayPnL <= -InpMaxDailyLoss)
   {
      ClosePositionsByDir(0, "MAX_DAILY_LOSS", closeMan);
      g_haltedToday = true;
      g_haltReason  = StringFormat("Max Daily Loss Hit (%.2f)", dayPnL);
      NotifyUser(_Symbol + " " + g_haltReason + " - Trading stopped today.");
      return;
   }

   if(InpDailyProfitTgt > 0.0 && dayPnL >= InpDailyProfitTgt)
   {
      if(InpStopAfterTPHit)
      {
         ClosePositionsByDir(0, "DAILY_PROFIT_TARGET", closeMan);
         g_haltedToday = true;
         g_haltReason  = StringFormat("Daily Profit Target Hit (+%.2f)", dayPnL);
         NotifyUser(_Symbol + " " + g_haltReason + " - Trading stopped today.");
      }
   }
}

//+------------------------------------------------------------------+
//| Prop Firm Daily Tracking via OnTradeTransaction                  |
//+------------------------------------------------------------------+
void OnTradeTransaction(const MqlTradeTransaction &trans,
                        const MqlTradeRequest &request,
                        const MqlTradeResult &result)
{
   if(trans.type != TRADE_TRANSACTION_DEAL_ADD) return;
   if(!HistoryDealSelect(trans.deal)) return;

   if(HistoryDealGetString(trans.deal, DEAL_SYMBOL) != _Symbol) return;
   ulong magic = (ulong)HistoryDealGetInteger(trans.deal, DEAL_MAGIC);
   if(magic != InpMagicNumber && !(InpTrackManualTrades && magic == 0)) return;
   if((ENUM_DEAL_ENTRY)HistoryDealGetInteger(trans.deal, DEAL_ENTRY) != DEAL_ENTRY_OUT) return;

   double dealProfit = HistoryDealGetDouble(trans.deal, DEAL_PROFIT)
                     + HistoryDealGetDouble(trans.deal, DEAL_SWAP)
                     + HistoryDealGetDouble(trans.deal, DEAL_COMMISSION);
   ENUM_DEAL_REASON reason = (ENUM_DEAL_REASON)HistoryDealGetInteger(trans.deal, DEAL_REASON);
   ENUM_DEAL_TYPE   dType  = (ENUM_DEAL_TYPE)HistoryDealGetInteger(trans.deal, DEAL_TYPE);
   // Closing deal type is opposite of position direction: DEAL_TYPE_SELL closes a BUY (+1)
   int closedPosDir = (dType == DEAL_TYPE_SELL) ? 1 : -1;

   // Prop Firm Rule:
   // - If profitable (or TP hit), lock next day's direction to opposite & halt today (if StopAfterTPHit)
   // - If SL / loss hit, do NOT halt today -> keep trading setups until Daily Profit Target / TP is hit!
   if(InpPropFirmDailyAlt && magic == InpMagicNumber)
   {
      if(dealProfit > 0.0 || reason == DEAL_REASON_TP)
      {
         g_nextAllowedDir = -closedPosDir;
         if(InpStopAfterTPHit && !g_haltedToday)
         {
            g_haltedToday = true;
            g_haltReason  = StringFormat("Win/TP (+%.2f) -> Next Day %s",
                                         dealProfit, (g_nextAllowedDir == 1 ? "BUY" : "SELL"));
            NotifyUser(_Symbol + " " + g_haltReason);
         }
         return;
      }
      else
      {
         // Loss / SL hit: reset direction lock & allow next valid BUY or SELL setup until Daily TP!
         if(GetOpenEAPositionDir() == 0)
            g_lastSignalDir = 0;
         g_nextAllowedDir = 0;
         NotifyUser(StringFormat("%s Loss/SL (%.2f) - Continuing setups until Daily TP.", _Symbol, dealProfit));
      }
   }

   if(InpStopAfterTPHit && !g_haltedToday && reason == DEAL_REASON_TP)
   {
      g_haltedToday = true;
      g_haltReason  = "Take Profit Hit";
      NotifyUser(_Symbol + " Take Profit Hit - Stopping trading for today.");
   }
}

//+------------------------------------------------------------------+
//| Visual-Only Premium / Discount Zones (NO Trade Entries)          |
//+------------------------------------------------------------------+
void SetZoneLabel(const string name, const string text, const datetime t2, const double price, const color txtColor)
{
   if(ObjectFind(0, name) < 0)
      ObjectCreate(0, name, OBJ_TEXT, 0, t2, price);
   ObjectMove(0, name, 0, t2, price);
   ObjectSetString(0, name, OBJPROP_TEXT, text);
   ObjectSetInteger(0, name, OBJPROP_COLOR, txtColor);
   ObjectSetInteger(0, name, OBJPROP_FONTSIZE, 9);
   ObjectSetInteger(0, name, OBJPROP_ANCHOR, ANCHOR_RIGHT);
   ObjectSetInteger(0, name, OBJPROP_SELECTABLE, false);
   ObjectSetInteger(0, name, OBJPROP_BACK, false);
}

void UpdateVisualZonesOnly()
{
   if(!InpShowZones) { ObjectsDeleteAll(0, "PDE_Zone"); return; }

   int lb = MathMax(20, MathMin(5000, InpSwingLookback));
   if(iBars(_Symbol, _Period) < lb + 5) return;

   double highs[], lows[];
   datetime times[];
   ArraySetAsSeries(highs, true);
   ArraySetAsSeries(lows, true);
   ArraySetAsSeries(times, true);

   if(CopyHigh(_Symbol, _Period, 1, lb, highs) < lb) return;
   if(CopyLow(_Symbol, _Period, 1, lb, lows) < lb)   return;
   if(CopyTime(_Symbol, _Period, 1, lb, times) < lb) return;

   double rHigh = highs[0], rLow = lows[0];
   int highIdx = 0, lowIdx = 0;
   for(int i = 1; i < lb; i++)
   {
      if(highs[i] > rHigh) { rHigh = highs[i]; highIdx = i; }
      if(lows[i]  < rLow)  { rLow  = lows[i];  lowIdx  = i; }
   }
   if(rHigh <= 0.0 || rLow <= 0.0 || rHigh <= rLow) return;

   double range   = rHigh - rLow;
   double w       = range * InpZoneWidthPct / 100.0;
   double eqMid   = (rHigh + rLow) / 2.0;
   double premTop = rHigh, premBot = rHigh - w;
   double discBot = rLow,  discTop = rLow + w;
   double eqTop   = eqMid + w / 2.0, eqBot = eqMid - w / 2.0;

   datetime t1 = times[MathMax(highIdx, lowIdx)];
   datetime t2 = iTime(_Symbol, _Period, 0) + (datetime)(PeriodSeconds(_Period) * 10);

   if(ObjectFind(0, "PDE_ZonePrem") < 0)
      ObjectCreate(0, "PDE_ZonePrem", OBJ_RECTANGLE, 0, t1, premTop, t2, premBot);
   ObjectMove(0, "PDE_ZonePrem", 0, t1, premTop);
   ObjectMove(0, "PDE_ZonePrem", 1, t2, premBot);
   ObjectSetInteger(0, "PDE_ZonePrem", OBJPROP_COLOR, InpPremiumColor);
   ObjectSetInteger(0, "PDE_ZonePrem", OBJPROP_FILL, true);
   ObjectSetInteger(0, "PDE_ZonePrem", OBJPROP_BACK, true);
   ObjectSetInteger(0, "PDE_ZonePrem", OBJPROP_SELECTABLE, false);
   SetZoneLabel("PDE_ZonePremLbl", "Premium (Visual)", t2, (premTop + premBot) / 2.0, clrMaroon);

   if(ObjectFind(0, "PDE_ZoneEq") < 0)
      ObjectCreate(0, "PDE_ZoneEq", OBJ_RECTANGLE, 0, t1, eqTop, t2, eqBot);
   ObjectMove(0, "PDE_ZoneEq", 0, t1, eqTop);
   ObjectMove(0, "PDE_ZoneEq", 1, t2, eqBot);
   ObjectSetInteger(0, "PDE_ZoneEq", OBJPROP_COLOR, InpEqColor);
   ObjectSetInteger(0, "PDE_ZoneEq", OBJPROP_FILL, true);
   ObjectSetInteger(0, "PDE_ZoneEq", OBJPROP_BACK, true);
   ObjectSetInteger(0, "PDE_ZoneEq", OBJPROP_SELECTABLE, false);
   SetZoneLabel("PDE_ZoneEqLbl", "Equilibrium", t2, eqMid, clrDimGray);

   if(ObjectFind(0, "PDE_ZoneDisc") < 0)
      ObjectCreate(0, "PDE_ZoneDisc", OBJ_RECTANGLE, 0, t1, discTop, t2, discBot);
   ObjectMove(0, "PDE_ZoneDisc", 0, t1, discTop);
   ObjectMove(0, "PDE_ZoneDisc", 1, t2, discBot);
   ObjectSetInteger(0, "PDE_ZoneDisc", OBJPROP_COLOR, InpDiscountColor);
   ObjectSetInteger(0, "PDE_ZoneDisc", OBJPROP_FILL, true);
   ObjectSetInteger(0, "PDE_ZoneDisc", OBJPROP_BACK, true);
   ObjectSetInteger(0, "PDE_ZoneDisc", OBJPROP_SELECTABLE, false);
   SetZoneLabel("PDE_ZoneDiscLbl", "Discount (Visual)", t2, (discTop + discBot) / 2.0, clrDarkGreen);
}

//+------------------------------------------------------------------+
//| On-Chart Manual Trade Buttons                                    |
//+------------------------------------------------------------------+
void CreateButton(const string name, const string text, const int x, const int y, const int w, const int h, const color bg)
{
   if(ObjectFind(0, name) < 0)
      ObjectCreate(0, name, OBJ_BUTTON, 0, 0, 0);
   ObjectSetInteger(0, name, OBJPROP_CORNER, CORNER_RIGHT_UPPER);
   ObjectSetInteger(0, name, OBJPROP_XDISTANCE, x);
   ObjectSetInteger(0, name, OBJPROP_YDISTANCE, y);
   ObjectSetInteger(0, name, OBJPROP_XSIZE, w);
   ObjectSetInteger(0, name, OBJPROP_YSIZE, h);
   ObjectSetString(0, name, OBJPROP_TEXT, text);
   ObjectSetInteger(0, name, OBJPROP_BGCOLOR, bg);
   ObjectSetInteger(0, name, OBJPROP_COLOR, clrWhite);
   ObjectSetInteger(0, name, OBJPROP_FONTSIZE, 9);
   ObjectSetInteger(0, name, OBJPROP_SELECTABLE, false);
}

void UpdateManualPanel()
{
   if(!InpShowManualPanel || MQLInfoInteger(MQL_TESTER))
   {
      ObjectsDeleteAll(0, "PDE_Btn");
      return;
   }
   CreateButton("PDE_BtnBuy",   "Manual BUY",  190, 25, 85, 24, clrSeaGreen);
   CreateButton("PDE_BtnSell",  "Manual SELL", 100, 25, 85, 24, clrCrimson);
   CreateButton("PDE_BtnClose", "Close All",   190, 54, 175, 22, clrDimGray);
}

void OnChartEvent(const int id, const long &lparam, const double &dparam, const string &sparam)
{
   if(id != CHARTEVENT_OBJECT_CLICK) return;

   if(sparam == "PDE_BtnBuy")
   {
      ObjectSetInteger(0, "PDE_BtnBuy", OBJPROP_STATE, false);
      OpenTrade(1, true);
   }
   else if(sparam == "PDE_BtnSell")
   {
      ObjectSetInteger(0, "PDE_BtnSell", OBJPROP_STATE, false);
      OpenTrade(-1, true);
   }
   else if(sparam == "PDE_BtnClose")
   {
      ObjectSetInteger(0, "PDE_BtnClose", OBJPROP_STATE, false);
      ClosePositionsByDir(0, "MANUAL_CLOSE_BTN", true);
   }
   ChartRedraw(0);
}

//+------------------------------------------------------------------+
//| O(1) Incremental BSM Wave + Signal Calculation (<1ms per bar)    |
//+------------------------------------------------------------------+
void PushWavePoint(const double fVal, const double sVal, const double aVal)
{
   if(fVal == EMPTY_VALUE || sVal == EMPTY_VALUE || aVal == EMPTY_VALUE ||
      fVal > 1e100 || sVal > 1e100 || aVal > 1e100)
      return;

   int slowP = MathMax(3, InpBsmSlowLen);
   int fastP = MathMax(2, InpBsmFastLen);
   double vf        = MathMax(0.1, MathMin(20.0, InpBsmSmooth));
   double alphaW    = 2.0 / (MathMax(1.0, 3.0 * vf) + 1.0);
   double alpha1    = 2.0 / (MathMax(2.0, fastP * MathMin(vf, 5.0) * 0.6) + 1.0);
   double alphaNorm = 2.0 / (MathMax(200, slowP * 2) + 1.0);

   double rawDiff = fVal - sVal;
   double absDiff = MathAbs(rawDiff);
   g_absEma = (!g_waveInitialized || g_absEma <= 0.0)
              ? MathMax(absDiff, aVal * 0.5)
              : (g_absEma + alphaNorm * (absDiff - g_absEma));

   double val = rawDiff;
   if(InpBsmNormalizeATR)
   {
      double denom = MathMax(g_absEma, aVal * 0.25);
      val = (denom > 0.0) ? (rawDiff / denom) * InpBsmScaleMult : 0.0;
   }

   double newWave = val, newSig = val;
   int    newCol  = 0;

   if(!g_waveInitialized)
   {
      g_waveInitialized = true;
   }
   else
   {
      newWave = g_waveHist[0] + alphaW * (val - g_waveHist[0]);
      newSig  = g_sigHist[0]  + alpha1 * (newWave - g_sigHist[0]);
      double slope = newWave - g_waveHist[0];
      newCol = (MathAbs(slope) < InpBsmFlatFilter) ? g_colHist[0] : ((slope > 0.0) ? 0 : 1);
   }

   int sz = ArraySize(g_waveHist);
   for(int k = sz - 1; k > 0; k--)
   {
      g_waveHist[k] = g_waveHist[k - 1];
      g_sigHist[k]  = g_sigHist[k - 1];
      g_colHist[k]  = g_colHist[k - 1];
   }
   g_waveHist[0] = newWave;
   g_sigHist[0]  = newSig;
   g_colHist[0]  = newCol;
}

bool UpdateIncrementalBsmWave()
{
   datetime bar1 = iTime(_Symbol, _Period, 1);
   if(bar1 <= 0) return false;

   if(!g_waveInitialized)
   {
      int slowP = MathMax(3, InpBsmSlowLen);
      int lookback = MathMin(iBars(_Symbol, _Period) - 1, MathMax(1500, slowP * 3));
      if(lookback < slowP + 10) return false;

      double fastArr[], slowArr[], atrArr[];
      if(CopyBuffer(g_fastHandle, 0, 1, lookback, fastArr) < lookback) return false;
      if(CopyBuffer(g_slowHandle, 0, 1, lookback, slowArr) < lookback) return false;
      if(CopyBuffer(g_atrHandle,  0, 1, lookback, atrArr)  < lookback) return false;

      for(int i = 0; i < lookback; i++)
         PushWavePoint(fastArr[i], slowArr[i], atrArr[i]);

      g_waveLastCalcBar = bar1;
      return g_waveInitialized;
   }

   if(bar1 == g_waveLastCalcBar)
      return true;

   double f1[1], s1[1], a1[1];
   if(CopyBuffer(g_fastHandle, 0, 1, 1, f1) < 1) return false;
   if(CopyBuffer(g_slowHandle, 0, 1, 1, s1) < 1) return false;
   if(CopyBuffer(g_atrHandle,  0, 1, 1, a1) < 1) return false;

   PushWavePoint(f1[0], s1[0], a1[0]);
   g_waveLastCalcBar = bar1;
   return true;
}

//+------------------------------------------------------------------+
//| Execute BSM Wave Signal: Close Opposite & Enter Swing Trade      |
//+------------------------------------------------------------------+
void ExecuteBsmSignal(const int sigDir, const string reasonText)
{
   if(sigDir == g_lastSignalDir)
      return;

   // Always allow closing an opposite open EA position on opposite signal
   int closedCnt = 0;
   double closedNetPnl = 0.0;
   if(!ClosePositionsByDirEx(-sigDir, "OPPOSITE_BSM_WAVE", false, closedCnt, closedNetPnl))
      return;

   // Prop Firm Mode: if opposite trade just closed in profit, lock tomorrow to sigDir & stop today
   if(InpPropFirmDailyAlt && closedCnt > 0)
   {
      if(closedNetPnl > 0.0)
      {
         g_nextAllowedDir = sigDir;
         g_lastSignalDir  = -sigDir;
         if(InpStopAfterTPHit && !g_haltedToday)
         {
            g_haltedToday = true;
            g_haltReason  = StringFormat("Win (+%.2f) -> Next Day %s",
                                         closedNetPnl, (g_nextAllowedDir == 1 ? "BUY" : "SELL"));
            NotifyUser(_Symbol + " " + g_haltReason);
            return;
         }
      }
      else
      {
         // Opposite close was a loss -> stay active today to recover until profit/TP
         g_nextAllowedDir = 0;
      }
   }

   // Prop Firm Mode: if today's direction is locked to opposite, wait for next day
   if(InpPropFirmDailyAlt && g_nextAllowedDir != 0 && sigDir != g_nextAllowedDir)
      return;

   if(GetOpenEAPositionDir() == sigDir)
   {
      g_lastSignalDir = sigDir;
      return;
   }

   if(OpenTrade(sigDir, false))
   {
      g_lastSignalDir   = sigDir;
      g_lastTradeReason = reasonText;
      NotifyUser(_Symbol + " Reason: " + reasonText);
   }
}

//+------------------------------------------------------------------+
//| OnInit / OnDeinit                                                |
//+------------------------------------------------------------------+
int OnInit()
{
   ObjectsDeleteAll(0, "PDE_");
   g_trade.SetExpertMagicNumber(InpMagicNumber);
   g_trade.SetDeviationInPoints(InpSlippagePts);
   g_trade.SetTypeFilling(GetBestFillingMode(_Symbol));

   int fastP = MathMax(2, InpBsmFastLen);
   int slowP = MathMax(fastP + 1, InpBsmSlowLen);
   g_fastHandle = iMA(_Symbol, _Period, fastP, 0, MODE_EMA, PRICE_CLOSE);
   g_slowHandle = iMA(_Symbol, _Period, slowP, 0, MODE_EMA, PRICE_CLOSE);
   g_atrHandle  = iATR(_Symbol, _Period, slowP);

   if(g_fastHandle == INVALID_HANDLE || g_slowHandle == INVALID_HANDLE || g_atrHandle == INVALID_HANDLE)
   {
      Print("[BSM_Wave_v5] ERROR: Failed to create MA/ATR handles.");
      return INIT_FAILED;
   }

   int histSz = MathMax(10, MathMin(20, InpConfirmBars + 5));
   ArrayResize(g_waveHist, histSz);
   ArrayResize(g_sigHist,  histSz);
   ArrayResize(g_colHist,  histSz);
   ArrayInitialize(g_waveHist, 0.0);
   ArrayInitialize(g_sigHist,  0.0);
   ArrayInitialize(g_colHist,  0);

   g_waveInitialized = false;
   g_waveLastCalcBar = 0;
   g_absEma          = 0.0;
   g_lastSignalDir   = GetOpenEAPositionDir();
   g_nextAllowedDir  = 0;
   g_lastBarTime     = 0;
   g_curDayKey       = GetBrokerDayKey();
   g_dayStartEquity  = AccountInfoDouble(ACCOUNT_EQUITY);
   g_haltedToday     = false;
   g_haltReason      = "";
   g_lastTradeReason = "Waiting for BSM Wave setup...";

   UpdateManualPanel();
   return INIT_SUCCEEDED;
}

void OnDeinit(const int reason)
{
   if(g_fastHandle != INVALID_HANDLE) IndicatorRelease(g_fastHandle);
   if(g_slowHandle != INVALID_HANDLE) IndicatorRelease(g_slowHandle);
   if(g_atrHandle  != INVALID_HANDLE) IndicatorRelease(g_atrHandle);

   if(!MQLInfoInteger(MQL_TESTER))
      ObjectsDeleteAll(0, "PDE_");
   Comment("");
}

//+------------------------------------------------------------------+
//| OnTick (O(1) Closed-Bar Swing Evaluation + Pullback Filter)      |
//+------------------------------------------------------------------+
void OnTick()
{
   UpdateDailyLimits();

   datetime bar0 = iTime(_Symbol, _Period, 0);
   if(bar0 <= 0 || bar0 == g_lastBarTime)
      return;
   g_lastBarTime = bar0;

   UpdateVisualZonesOnly();

   if(!UpdateIncrementalBsmWave())
      return;

   int confBars = MathMax(1, MathMin(5, InpConfirmBars));
   double w1 = g_waveHist[0];
   double wPrev = g_waveHist[confBars];
   int    c1 = g_colHist[0];

   // Check color held for InpConfirmBars consecutive closed bars
   bool colorHeld = true;
   for(int b = 1; b < confBars; b++)
   {
      if(g_colHist[b] != c1) { colorHeld = false; break; }
   }
   bool freshFlip   = (!InpRequireColorFlip || g_colHist[confBars] != c1);
   bool buySigCross = (w1 > g_sigHist[0] && g_waveHist[1] <= g_sigHist[1]);
   bool sellSigCross= (w1 < g_sigHist[0] && g_waveHist[1] >= g_sigHist[1]);
   bool notFlat     = (InpBsmFlatFilter <= 0.0 || MathAbs(w1 - g_waveHist[1]) >= InpBsmFlatFilter);

   // Signal-line cross confirmation (catches flip+cross OR fresh cross while color already held)
   bool sigBuyOk  = (!InpRequireSignalCross || w1 > g_sigHist[0]);
   bool sigSellOk = (!InpRequireSignalCross || w1 < g_sigHist[0]);
   bool buyTrigger  = (freshFlip || (InpRequireSignalCross && buySigCross));
   bool sellTrigger = (freshFlip || (InpRequireSignalCross && sellSigCross));

   double buyLvl  = InpUseZoneLevels ? MathMax(-100.0, MathMin(0.0,  InpBuyZoneLevel))  : 1e9;
   double sellLvl = InpUseZoneLevels ? MathMin(100.0,  MathMax(0.0,  InpSellZoneLevel)) : -1e9;

   int sigDir = 0;
   string sigReason = "";

   if(notFlat && colorHeld && buyTrigger && c1 == 0 && sigBuyOk && MathMin(w1, wPrev) <= buyLvl)
   {
      sigDir    = 1;
      sigReason = StringFormat("BUY @ %.2f (Confirmed %d bars, Cross=%s)",
                               w1, confBars, (InpRequireSignalCross ? "ON" : "OFF"));
   }
   else if(notFlat && colorHeld && sellTrigger && c1 == 1 && sigSellOk && MathMax(w1, wPrev) >= sellLvl)
   {
      sigDir    = -1;
      sigReason = StringFormat("SELL @ %.2f (Confirmed %d bars, Cross=%s)",
                               w1, confBars, (InpRequireSignalCross ? "ON" : "OFF"));
   }

   if(sigDir != 0)
      ExecuteBsmSignal(sigDir, sigReason);

   // Compact HUD
   double dayPnL  = AccountInfoDouble(ACCOUNT_EQUITY) - g_dayStartEquity;
   string colStr  = (c1 == 0) ? "GREEN" : "RED";
   string propStr = InpPropFirmDailyAlt
                  ? (g_nextAllowedDir == 1 ? "PropNext: BUY" : (g_nextAllowedDir == -1 ? "PropNext: SELL" : "PropNext: ANY"))
                  : "PropMode: OFF";
   string stStr   = g_haltedToday ? ("HALTED: " + g_haltReason)
                  : (IsWithinBrokerTimeWindow() ? "ACTIVE" : "OUTSIDE TIME");

   Comment(StringFormat("BSM_Wave_Zone_EA_v5 | %s %s | %s\nWave[1]: %.2f (%s) | Sig: %.2f | Confirm=%d | %s\nDay PnL: %.2f | Manual: %d | Last: %s",
                        _Symbol, EnumToString(_Period), stStr,
                        w1, colStr, g_sigHist[0], confBars, propStr,
                        dayPnL, CountManualPositions(), g_lastTradeReason));
}
//+------------------------------------------------------------------+
