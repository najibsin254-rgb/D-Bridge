//+------------------------------------------------------------------+
//|                                              d_bridge_panel.mq5   |
//|   D-Bridge Rise/Fall panel for MetaTrader 5                       |
//|                                                                  |
//|   Places CALL (Rise) and PUT (Fall) contracts on a Deriv account   |
//|   straight from the chart, with an expiry and a stake amount.      |
//|                                                                  |
//|   Setup:                                                          |
//|   1. Run d_bridge.py and log in to Deriv.                          |
//|   2. Copy the TOKEN printed in that terminal into ApiToken below.  |
//|   3. MT5: Tools > Options > Expert Advisors > tick "Allow WebRequest|
//|      for listed URL" and add:  http://127.0.0.1:8765               |
//|   4. Attach this EA to a Deriv chart and allow Algo Trading.       |
//+------------------------------------------------------------------+
#property copyright "D-Bridge"
#property version   "1.00"
#property description "Rise/Fall panel that places contracts through the local D-Bridge API."

input string ApiBaseUrl   = "http://127.0.0.1:8765";  // D-Bridge address
input string ApiToken     = "";                        // TOKEN from the D-Bridge terminal
input double DefaultStake = 1.00;                      // Starting stake
input int    TimeoutMs    = 5000;                      // Request timeout (ms)
input bool   ShowBalances = true;                      // Show Deriv balances on the panel

#define PANEL_X      10
#define PANEL_Y      20
#define PANEL_W      250
#define PANEL_H      268

#define OBJ_BG       "DBR_BG"
#define OBJ_TITLE    "DBR_TITLE"
#define OBJ_STAKE_L  "DBR_STAKE_L"
#define OBJ_STAKE    "DBR_STAKE"
#define OBJ_EXP_L    "DBR_EXP_L"
#define OBJ_EXP      "DBR_EXP"
#define OBJ_CALL     "DBR_CALL"
#define OBJ_PUT      "DBR_PUT"
#define OBJ_STATUS   "DBR_STATUS"
#define OBJ_RESULT   "DBR_RESULT"
#define OBJ_OPEN     "DBR_OPEN"
#define OBJ_BALANCE  "DBR_BALANCE"

int    g_expiry_options[] = {1, 2, 3, 5, 10, 15, 30, 60};
int    g_expiry_index     = 2;

double g_stake            = 1.00;
string g_status           = "Starting...";
string g_result           = "";
string g_open             = "";
string g_balance          = "";
bool   g_busy             = false;
int    g_request_seq      = 0;

color  C_BG       = C'24,26,32';
color  C_BORDER   = C'58,63,74';
color  C_TEXT     = C'198,202,212';
color  C_DIM      = C'138,144,158';
color  C_CALL     = C'22,163,74';
color  C_PUT      = C'190,40,45';
color  C_INPUT    = C'38,41,50';


//+------------------------------------------------------------------+
//| Small JSON helpers                                               |
//+------------------------------------------------------------------+
string JsonValue(const string json, const string key)
{
   string token = "\"" + key + "\"";
   int key_pos = StringFind(json, token);
   if(key_pos < 0)
      return "";

   int colon_pos = StringFind(json, ":", key_pos + StringLen(token));
   if(colon_pos < 0)
      return "";

   int value_start = colon_pos + 1;
   while(value_start < StringLen(json))
   {
      ushort ch = StringGetCharacter(json, value_start);
      if(ch != ' ' && ch != '\t' && ch != '\r' && ch != '\n')
         break;
      value_start++;
   }
   if(value_start >= StringLen(json))
      return "";

   ushort first_char = StringGetCharacter(json, value_start);

   if(first_char == '"')
   {
      int value_end = value_start + 1;
      bool escaped = false;
      while(value_end < StringLen(json))
      {
         ushort ch = StringGetCharacter(json, value_end);
         if(escaped)
         {
            escaped = false;
            value_end++;
            continue;
         }
         if(ch == '\\')
         {
            escaped = true;
            value_end++;
            continue;
         }
         if(ch == '"')
            break;
         value_end++;
      }
      return StringSubstr(json, value_start + 1, value_end - value_start - 1);
   }

   int value_end = value_start;
   while(value_end < StringLen(json))
   {
      ushort ch = StringGetCharacter(json, value_end);
      if(ch == ',' || ch == '}' || ch == ']')
         break;
      value_end++;
   }

   string raw = StringSubstr(json, value_start, value_end - value_start);
   StringTrimLeft(raw);
   StringTrimRight(raw);
   return raw;
}


string JsonEscape(const string value)
{
   string escaped = "";
   for(int i = 0; i < StringLen(value); i++)
   {
      ushort ch = StringGetCharacter(value, i);
      if(ch == '"' || ch == '\\')
         escaped += "\\" + ShortToString(ch);
      else if(ch < 32)
         escaped += " ";
      else
         escaped += ShortToString(ch);
   }
   return escaped;
}

//+------------------------------------------------------------------+
//| HTTP against the local D-Bridge API                              |
//+------------------------------------------------------------------+
bool ApiRequest(const string method, const string endpoint, const string body,
                string &response, int &status)
{
   response = "";
   status = -1;

   if(StringLen(ApiToken) == 0)
   {
      g_status = "No API token: paste the TOKEN from the D-Bridge terminal.";
      return false;
   }

   string url = ApiBaseUrl + endpoint;
   string headers = "Content-Type: application/json\r\n"
                    "X-D-Bridge-Token: " + ApiToken + "\r\n";

   char data[];
   char result[];
   string result_headers;

   if(StringLen(body) > 0)
   {
      int size = StringToCharArray(body, data, 0, WHOLE_ARRAY, CP_UTF8);
      if(size > 0)
      {
         size--;
         ArrayResize(data, size);
      }
   }
   else
      ArrayResize(data, 0);

   ResetLastError();
   status = WebRequest(method, url, headers, TimeoutMs, data, result, result_headers);

   if(status == -1)
   {
      int error_code = GetLastError();
      g_status = "D-Bridge not reachable (" + IntegerToString(error_code)
                 + "). Add " + ApiBaseUrl
                 + " to Tools > Options > Expert Advisors.";
      return false;
   }

   response = CharArrayToString(result, 0, -1, CP_UTF8);
   return true;
}


string DescribeFailure(int status, const string response)
{
   string detail = JsonValue(response, "detail");
   if(StringLen(detail) > 0)
      return "HTTP " + IntegerToString(status) + ": " + detail;

   if(status == 400) return "HTTP 400: request rejected.";
   if(status == 401) return "HTTP 401: log in to Deriv in D-Bridge.";
   if(status == 403) return "HTTP 403: token rejected. Copy the current TOKEN.";
   if(status == 409) return "HTTP 409: trading is not armed in D-Bridge.";
   if(status == 502) return "HTTP 502: Deriv rejected the contract.";
   if(status == 504) return "HTTP 504: Deriv did not answer in time.";

   return "HTTP " + IntegerToString(status);
}

//+------------------------------------------------------------------+
//| Panel drawing                                                    |
//+------------------------------------------------------------------+
void MakeButton(const string name, const int x, const int y, const int w,
                const int h, const string text, const color bg,
                const color fg, const int font_size = 10)
{
   if(ObjectFind(0, name) < 0)
      ObjectCreate(0, name, OBJ_BUTTON, 0, 0, 0);

   ObjectSetInteger(0, name, OBJPROP_CORNER, CORNER_LEFT_UPPER);
   ObjectSetInteger(0, name, OBJPROP_XDISTANCE, x);
   ObjectSetInteger(0, name, OBJPROP_YDISTANCE, y);
   ObjectSetInteger(0, name, OBJPROP_XSIZE, w);
   ObjectSetInteger(0, name, OBJPROP_YSIZE, h);
   ObjectSetString(0, name, OBJPROP_TEXT, text);
   ObjectSetInteger(0, name, OBJPROP_BGCOLOR, bg);
   ObjectSetInteger(0, name, OBJPROP_COLOR, fg);
   ObjectSetInteger(0, name, OBJPROP_BORDER_COLOR, C_BORDER);
   ObjectSetInteger(0, name, OBJPROP_FONTSIZE, font_size);
   ObjectSetString(0, name, OBJPROP_FONT, "Arial");
   ObjectSetInteger(0, name, OBJPROP_STATE, false);
   ObjectSetInteger(0, name, OBJPROP_SELECTABLE, false);
   ObjectSetInteger(0, name, OBJPROP_ZORDER, 10);
}

void MakeLabel(const string name, const int x, const int y, const int w,
               const int h, const string text, const color fg,
               const int font_size = 9, const bool bold = false)
{
   if(ObjectFind(0, name) < 0)
      ObjectCreate(0, name, OBJ_LABEL, 0, 0, 0);

   ObjectSetInteger(0, name, OBJPROP_CORNER, CORNER_LEFT_UPPER);
   ObjectSetInteger(0, name, OBJPROP_XDISTANCE, x);
   ObjectSetInteger(0, name, OBJPROP_YDISTANCE, y);
   ObjectSetString(0, name, OBJPROP_TEXT, text);
   ObjectSetInteger(0, name, OBJPROP_COLOR, fg);
   ObjectSetInteger(0, name, OBJPROP_FONTSIZE, font_size);
   ObjectSetString(0, name, OBJPROP_FONT, bold ? "Arial Bold" : "Arial");
   ObjectSetInteger(0, name, OBJPROP_SELECTABLE, false);
   ObjectSetInteger(0, name, OBJPROP_ZORDER, 10);
}

string ExpiryLabel()
{
   int minutes = g_expiry_options[g_expiry_index];
   if(minutes >= 60)
      return IntegerToString(minutes / 60) + " hour";
   return IntegerToString(minutes) + " min";
}

void DrawPanel()
{
   int x = PANEL_X;
   int y = PANEL_Y;

   if(ObjectFind(0, OBJ_BG) < 0)
      ObjectCreate(0, OBJ_BG, OBJ_RECTANGLE_LABEL, 0, 0, 0);

   ObjectSetInteger(0, OBJ_BG, OBJPROP_CORNER, CORNER_LEFT_UPPER);
   ObjectSetInteger(0, OBJ_BG, OBJPROP_XDISTANCE, x);
   ObjectSetInteger(0, OBJ_BG, OBJPROP_YDISTANCE, y);
   ObjectSetInteger(0, OBJ_BG, OBJPROP_XSIZE, PANEL_W);
   ObjectSetInteger(0, OBJ_BG, OBJPROP_YSIZE, PANEL_H);
   ObjectSetInteger(0, OBJ_BG, OBJPROP_BGCOLOR, C_BG);
   ObjectSetInteger(0, OBJ_BG, OBJPROP_BORDER_TYPE, BORDER_FLAT);
   ObjectSetInteger(0, OBJ_BG, OBJPROP_COLOR, C_BORDER);
   ObjectSetInteger(0, OBJ_BG, OBJPROP_BACK, false);
   ObjectSetInteger(0, OBJ_BG, OBJPROP_SELECTABLE, false);
   ObjectSetInteger(0, OBJ_BG, OBJPROP_ZORDER, 0);

   MakeLabel(OBJ_TITLE, x + 12, y + 8, PANEL_W, 18, "D-BRIDGE  RISE / FALL",
             C_TEXT, 10, true);

   //--- stake field
   MakeLabel(OBJ_STAKE_L, x + 12, y + 34, 90, 16, "Stake", C_DIM, 8);
   MakeButton(OBJ_STAKE, x + 12, y + 50, PANEL_W - 24, 30,
              DoubleToString(g_stake, 2), C_INPUT, C_TEXT, 12);

   //--- expiry field
   MakeLabel(OBJ_EXP_L, x + 12, y + 88, 90, 16, "Expiry", C_DIM, 8);
   MakeButton(OBJ_EXP, x + 12, y + 104, PANEL_W - 24, 30,
              ExpiryLabel() + "   >>", C_INPUT, C_TEXT, 11);

   //--- trade buttons
   int gap = 8;
   int button_w = (PANEL_W - 24 - gap) / 2;
   MakeButton(OBJ_CALL, x + 12, y + 146, button_w, 40, "CALL",
              C_CALL, clrWhite, 12);
   MakeButton(OBJ_PUT, x + 12 + button_w + gap, y + 146, button_w, 40,
              "PUT", C_PUT, clrWhite, 12);

   //--- status lines
   MakeLabel(OBJ_STATUS, x + 12, y + 194, PANEL_W - 24, 16, g_status,
             C_DIM, 8);
   MakeLabel(OBJ_RESULT, x + 12, y + 210, PANEL_W - 24, 16, g_result,
             C_TEXT, 8);
   MakeLabel(OBJ_OPEN, x + 12, y + 226, PANEL_W - 24, 16, g_open,
             C_DIM, 8);

   if(ShowBalances)
      MakeLabel(OBJ_BALANCE, x + 12, y + 242, PANEL_W - 24, 16, g_balance,
                C_DIM, 8);


   ChartRedraw(0);
}

void ClearPanelObjects()
{
   string names[] = {
      OBJ_BG, OBJ_TITLE, OBJ_STAKE_L, OBJ_STAKE, OBJ_EXP_L, OBJ_EXP,
      OBJ_CALL, OBJ_PUT, OBJ_STATUS, OBJ_RESULT, OBJ_OPEN, OBJ_BALANCE
   };


//+------------------------------------------------------------------+
//| Place a contract through the local API                           |
//+------------------------------------------------------------------+
bool PlaceTrade(const bool rise)
{
   if(g_busy)
      return false;

   if(g_stake <= 0.0)
   {
      g_status = "Stake must be greater than zero.";
      return false;
   }

   g_busy = true;
   g_status = "Sending " + (rise ? "CALL" : "PUT") + "...";
   DrawPanel();

   // A strictly increasing id: two rapid clicks of the same button must be two
   // distinct requests, or the bridge's replay guard would answer the second
   // one with the first trade's stored result.
   g_request_seq++;
   string request_id = IntegerToString((long)ChartID()) + "-"
                       + IntegerToString((long)TimeCurrent()) + "-"
                       + IntegerToString(g_request_seq);

   string body = "{"
                 "\"symbol\":\"" + JsonEscape(Symbol()) + "\","
                 "\"contract_type\":\"" + (rise ? "CALL" : "PUT") + "\","
                 "\"stake\":" + DoubleToString(g_stake, 2) + ","
                 "\"duration\":" + IntegerToString(g_expiry_options[g_expiry_index]) + ","
                 "\"duration_unit\":\"m\","
                 "\"basis\":\"stake\","
                 "\"request_id\":\"" + request_id + "\","
                 "\"confirm\":true"
                 "}";

   string response;
   int status;
   bool reachable = ApiRequest("POST", "/trade", body, response, status);

   g_busy = false;

   if(!reachable)
   {
      g_result = "";
      DrawPanel();
      return false;
   }

   if(status != 200)
   {
      g_result = DescribeFailure(status, response);
      g_status = "Trade rejected.";
      DrawPanel();
      return false;
   }

   string contract_id = JsonValue(response, "contract_id");
   string instrument  = JsonValue(response, "instrument");
   string payout      = JsonValue(response, "payout");
   string stake       = JsonValue(response, "stake");

   g_status = "Contract opened.";
   g_result = (rise ? "CALL " : "PUT ") + instrument + "  "
              + stake + " -> " + payout;
   g_open   = "Open: " + contract_id;

   Print("D-Bridge: opened ", contract_id, " ", (rise ? "CALL" : "PUT"), " ",
         instrument, " stake=", stake, " payout=", payout);

   DrawPanel();
   return true;
}


//+------------------------------------------------------------------+
//| Refresh connection state, balances and open contracts            |
//+------------------------------------------------------------------+
void RefreshStatus(const bool include_balances)
{
   string response;
   int status;

   if(!ApiRequest("GET", "/trade/api", "", response, status))
   {
      DrawPanel();
      return;
   }

   if(status != 200)
   {
      g_status = DescribeFailure(status, response);
      DrawPanel();
      return;
   }

   g_status = "Connected to D-Bridge";

   if(include_balances && ShowBalances)
   {
      string balance_response;
      int balance_status;
      if(ApiRequest("GET", "/balances", "", balance_response, balance_status)
         && balance_status == 200)
      {
         string demo = JsonValue(balance_response, "balance");
         string currency = JsonValue(balance_response, "currency");
         if(StringLen(demo) > 0 && demo != "null")
            g_balance = "Deriv balance: " + demo + " " + currency;
      }
   }

   string open_response;
   int open_status;
   if(ApiRequest("GET", "/trade/open", "", open_response, open_status)
      && open_status == 200)
   {
      string count = JsonValue(open_response, "count");
      if(StringLen(count) > 0)
         g_open = "Open contracts: " + count;
   }

   DrawPanel();
}


   for(int i = 0; i < ArraySize(names); i++)
      ObjectDelete(0, names[i]);
}

//+------------------------------------------------------------------+
//| Stake step: click cycles through sensible sizes                  |
//+------------------------------------------------------------------+
void StepStake()
{
   double steps[] = {1.0, 2.0, 5.0, 10.0, 25.0, 50.0, 100.0};
   int count = ArraySize(steps);

   for(int i = 0; i < count; i++)
   {
      if(g_stake < steps[i] - 0.001)
      {
         g_stake = steps[i];
         return;
      }
   }

   g_stake = steps[0];
}


void StepExpiry()
{
   g_expiry_index++;
   if(g_expiry_index >= ArraySize(g_expiry_options))
      g_expiry_index = 0;
}


//+------------------------------------------------------------------+
//| Expert initialization                                            |
//+------------------------------------------------------------------+
int OnInit()
{
   g_stake = DefaultStake > 0.0 ? DefaultStake : 1.0;

   if(StringLen(ApiToken) == 0)
      g_status = "Paste the TOKEN from D-Bridge into ApiToken.";
   else
      g_status = "Connecting...";

   DrawPanel();
   RefreshStatus(true);

   EventSetTimer(5);

   Print("D-Bridge panel started on ", Symbol(), ". API: ", ApiBaseUrl);
   return INIT_SUCCEEDED;
}


void OnDeinit(const int reason)
{
   EventKillTimer();
   ClearPanelObjects();
   ChartRedraw(0);
   Print("D-Bridge panel stopped.");
}


void OnTimer()
{
   RefreshStatus(true);
}


//+------------------------------------------------------------------+
//| Button handling                                                  |
//+------------------------------------------------------------------+
void OnChartEvent(const int id, const long &lparam, const double &dparam,
                  const string &sparam)
{
   if(id != CHARTEVENT_OBJECT_CLICK)
      return;

   if(sparam == OBJ_CALL)
   {
      ObjectSetInteger(0, OBJ_CALL, OBJPROP_STATE, false);
      PlaceTrade(true);
      ChartRedraw(0);
      return;
   }

   if(sparam == OBJ_PUT)
   {
      ObjectSetInteger(0, OBJ_PUT, OBJPROP_STATE, false);
      PlaceTrade(false);
      ChartRedraw(0);
      return;
   }

   if(sparam == OBJ_STAKE)
   {
      ObjectSetInteger(0, OBJ_STAKE, OBJPROP_STATE, false);
      StepStake();
      DrawPanel();
      return;
   }

   if(sparam == OBJ_EXP)
   {
      ObjectSetInteger(0, OBJ_EXP, OBJPROP_STATE, false);
      StepExpiry();
      DrawPanel();
      return;
   }
}


