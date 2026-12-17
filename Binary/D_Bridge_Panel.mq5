//+------------------------------------------------------------------+
//|                                             D_Bridge_Panel.mq5   |
//|   D-Bridge Rise/Fall panel (indicator half)                       |
//|                                                                  |
//|   This is the visible panel: stake, expiry, CALL and PUT.         |
//|   An indicator cannot use WebRequest, so this file never talks to |
//|   the bridge directly. It writes a request into the shared common  |
//|   folder, and D_Bridge_Connector.mq5 (an Expert Advisor) does the  |
//|   network call and writes the answer back.                        |
//|                                                                  |
//|   Setup:                                                          |
//|   1. Install BOTH files: this one in Indicators\Binary, and        |
//|      D_Bridge_Connector.mq5 in Experts\Binary.                     |
//|   2. Attach D_Bridge_Connector to ANY ONE chart (it can be hidden).|
//|      Fill in its ApiBaseUrl and ApiToken inputs there.            |
//|   3. Attach this indicator to a Deriv chart to get the panel.      |
//+------------------------------------------------------------------+
#property copyright "D-Bridge"
#property version   "1.00"
#property description "Rise/Fall panel. Needs D_Bridge_Connector EA running on any chart."
#property indicator_chart_window
#property indicator_plots 0

input double DefaultStake = 1.00;                    // Starting stake
input int    PanelX       = 10;                      // Panel X offset
input int    PanelY       = 20;                      // Panel Y offset
input bool   ShowBalance  = true;                    // Show deriv balance

#define PANEL_W      250
#define PANEL_H      268

#define OBJ_BG       "DBP_BG"
#define OBJ_TITLE    "DBP_TITLE"
#define OBJ_STAKE_L  "DBP_STAKE_L"
#define OBJ_STAKE    "DBP_STAKE"
#define OBJ_EXP_L    "DBP_EXP_L"
#define OBJ_EXP      "DBP_EXP"
#define OBJ_CALL     "DBP_CALL"
#define OBJ_PUT      "DBP_PUT"
#define OBJ_STATUS   "DBP_STATUS"
#define OBJ_RESULT   "DBP_RESULT"
#define OBJ_OPEN     "DBP_OPEN"
#define OBJ_BALANCE  "DBP_BAL"

//--- shared channel between this indicator and the connector EA
#define REQ_FILE     "dbridge_request.txt"
#define STS_FILE     "dbridge_status.txt"

int    g_expiry_options[] = {1, 2, 3, 5, 10, 15, 30, 60};
int    g_expiry_index     = 2;      // default 3 minutes

double g_stake        = 1.00;
string g_status       = "Waiting for connector...";
string g_result       = "";
string g_open         = "";
string g_balance      = "";
int    g_seq          = 0;          // last request we sent
int    g_result_seq   = 0;          // last result we displayed

color  C_BG, C_BORDER, C_TEXT, C_DIM, C_CALL, C_PUT, C_INPUT;


//+------------------------------------------------------------------+
//| Panel drawing                                                    |
//+------------------------------------------------------------------+
void InitColours()
{
   C_BG     = C'24,26,32';
   C_BORDER = C'58,63,74';
   C_TEXT   = C'198,202,212';
   C_DIM    = C'138,144,158';
   C_CALL   = C'22,163,74';
   C_PUT    = C'190,40,45';
   C_INPUT  = C'38,41,50';
}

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
   int x = PanelX;
   int y = PanelY;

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

   MakeLabel(OBJ_STAKE_L, x + 12, y + 34, 90, 16, "Stake", C_DIM, 8);
   MakeButton(OBJ_STAKE, x + 12, y + 50, PANEL_W - 24, 30,
              DoubleToString(g_stake, 2), C_INPUT, C_TEXT, 12);

   MakeLabel(OBJ_EXP_L, x + 12, y + 88, 90, 16, "Expiry", C_DIM, 8);
   MakeButton(OBJ_EXP, x + 12, y + 104, PANEL_W - 24, 30,
              ExpiryLabel() + "   >>", C_INPUT, C_TEXT, 11);

   int gap = 8;
   int button_w = (PANEL_W - 24 - gap) / 2;
   MakeButton(OBJ_CALL, x + 12, y + 146, button_w, 40, "CALL",
              C_CALL, clrWhite, 12);
   MakeButton(OBJ_PUT, x + 12 + button_w + gap, y + 146, button_w, 40,
              "PUT", C_PUT, clrWhite, 12);

   MakeLabel(OBJ_STATUS, x + 12, y + 194, PANEL_W - 24, 16, g_status,
             C_DIM, 8);
   MakeLabel(OBJ_RESULT, x + 12, y + 210, PANEL_W - 24, 16, g_result,
             C_TEXT, 8);
   MakeLabel(OBJ_OPEN, x + 12, y + 226, PANEL_W - 24, 16, g_open,
             C_DIM, 8);

   if(ShowBalance)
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

   for(int i = 0; i < ArraySize(names); i++)
      ObjectDelete(0, names[i]);
}

//+------------------------------------------------------------------+
//| Shared-file channel with the connector Expert Advisor            |
//|                                                                  |
//| Indicators are forbidden from calling WebRequest, so the panel    |
//| cannot reach the bridge itself. It writes a request to the common  |
//| folder and the connector EA performs the call.                    |
//+------------------------------------------------------------------+
bool WriteRequest(const bool rise)
{
   g_seq++;

   int handle = FileOpen(REQ_FILE, FILE_WRITE | FILE_TXT | FILE_ANSI | FILE_COMMON);
   if(handle == INVALID_HANDLE)
   {
      g_status = "Cannot write request file (error "
                 + IntegerToString(GetLastError()) + ").";
      return false;
   }

   FileWriteString(handle, "seq=" + IntegerToString(g_seq) + "\n");
   FileWriteString(handle, "symbol=" + Symbol() + "\n");
   FileWriteString(handle, "type=" + (rise ? "CALL" : "PUT") + "\n");
   FileWriteString(handle, "stake=" + DoubleToString(g_stake, 2) + "\n");
   FileWriteString(handle, "duration="
                  + IntegerToString(g_expiry_options[g_expiry_index]) + "\n");
   FileClose(handle);

   g_status = "Request sent to connector...";
   g_result = "";
   return true;
}


string ReadKey(const string body, const string key)
{
   string token = key + "=";
   int start = StringFind(body, token);
   if(start < 0)
      return "";

   start += StringLen(token);
   int end = StringFind(body, "\n", start);
   if(end < 0)
      end = StringLen(body);

   string value = StringSubstr(body, start, end - start);
   StringTrimLeft(value);
   StringTrimRight(value);
   return value;
}


void ReadStatus()
{
   if(!FileIsExist(STS_FILE, FILE_COMMON))
   {
      g_status = "Connector not running. Attach D_Bridge_Connector EA.";
      return;
   }

   int handle = FileOpen(STS_FILE, FILE_READ | FILE_TXT | FILE_ANSI | FILE_COMMON);
   if(handle == INVALID_HANDLE)
      return;

   string body = "";
   while(!FileIsEnding(handle))
      body += FileReadString(handle) + "\n";
   FileClose(handle);

   if(StringLen(body) == 0)
      return;

   string state = ReadKey(body, "state");
   string result_seq_text = ReadKey(body, "result_seq");

   if(state == "ready")
   {
      string balance = ReadKey(body, "balance");
      if(balance != "" && balance != "0.00" && ShowBalance)
         g_balance = "Deriv balance: " + balance;
      if(g_result == "")
         g_status = "Connected to D-Bridge";
      return;
   }

   if(state == "offline")
   {
      g_status = "Connector stopped.";
      return;
   }

   if(state == "result" || state == "error")
   {
      int incoming = (int)StringToInteger(result_seq_text);
      if(incoming > g_result_seq)
      {
         g_result_seq = incoming;
         g_result = ReadKey(body, "message");
         string open_count = ReadKey(body, "open");
         if(open_count != "")
            g_open = "Open contracts: " + open_count;
         g_status = (state == "result")
                    ? "Last request finished."
                    : "Request failed.";
      }
   }
}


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
//| Indicator lifecycle                                              |
//+------------------------------------------------------------------+
int OnInit()
{
   InitColours();

   g_stake = DefaultStake > 0.0 ? DefaultStake : 1.0;
   g_status = "Waiting for connector...";

   // Seed from the clock so re-attaching the indicator never rewinds the
   // counter below what the connector has already handled; a lower number
   // would make every later request look stale and be silently ignored.
   g_seq = (int)(TimeLocal() % 100000);

   if(!FileIsExist(STS_FILE, FILE_COMMON))
      g_status = "Attach D_Bridge_Connector EA to any chart first.";

   DrawPanel();

   EventSetTimer(1);

   Print("D-Bridge panel attached to ", Symbol(),
         ". Requests route through D_Bridge_Connector.");
   return INIT_SUCCEEDED;
}


void OnDeinit(const int reason)
{
   EventKillTimer();
   ClearPanelObjects();
   ChartRedraw(0);
}


int OnCalculate(const int rates_total,
                const int prev_calculated,
                const datetime &time[],
                const double &open[],
                const double &high[],
                const double &low[],
                const double &close[],
                const long &tick_volume[],
                const long &volume[],
                const int &spread[])
{
   return rates_total;
}


void OnTimer()
{
   ReadStatus();
   DrawPanel();
}


void OnChartEvent(const int id, const long &lparam, const double &dparam,
                  const string &sparam)
{
   if(id != CHARTEVENT_OBJECT_CLICK)
      return;

   if(sparam == OBJ_CALL)
   {
      ObjectSetInteger(0, OBJ_CALL, OBJPROP_STATE, false);
      if(WriteRequest(true))
         DrawPanel();
      ChartRedraw(0);
      return;
   }

   if(sparam == OBJ_PUT)
   {
      ObjectSetInteger(0, OBJ_PUT, OBJPROP_STATE, false);
      if(WriteRequest(false))
         DrawPanel();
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


