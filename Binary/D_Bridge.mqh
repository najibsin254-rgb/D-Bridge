//+------------------------------------------------------------------+
//|                                                   D_Bridge.mqh   |
//|   D-Bridge client library                                        |
//|                                                                  |
//|   Lets ANY Expert Advisor or indicator place Deriv Rise/Fall      |
//|   contracts without talking to the network itself.               |
//|                                                                  |
//|   Why a file channel: MQL5 forbids WebRequest and sockets inside  |
//|   indicators (error 4014), so a strategy cannot call the bridge    |
//|   directly. Instead the strategy drops a request into the shared   |
//|   common folder and D_Bridge_Connector.mq5, running as an EA, does |
//|   the HTTP call and writes the answer back.                       |
//|                                                                  |
//|   Usage from your own EA or indicator:                           |
//|                                                                  |
//|      #include <Binary/D_Bridge.mqh>                              |
//|                                                                  |
//|      int OnInit()                                                |
//|      {                                                           |
//|         DBridgeInit();                    // finds the connector |
//|         DBridgeTrade("CALL", 1.00, 5);    // Rise, $1, 5 minutes  |
//|         ...                                                      |
//|      }                                                           |
//|                                                                  |
//|      void OnTimer()                                              |
//|      {                                                           |
//|         DBridgePoll();                    // refresh state       |
//|         if(DBridgeHasNewResult())                                |
//|            Print("Trade finished: ", DBridgeLastMessage());      |
//|      }                                                           |
//+------------------------------------------------------------------+
#property copyright "D-Bridge"

#define DBR_REQ_FILE  "dbridge_request.txt"
#define DBR_STS_FILE  "dbridge_status.txt"

string   dbr_symbol        = "";
string   dbr_contract_type = "";
double   dbr_stake         = 0.0;
int      dbr_duration      = 0;

int      dbr_sent_seq      = 0;
int      dbr_seen_result   = 0;

string   dbr_state         = "unknown";
string   dbr_message       = "";
string   dbr_balance       = "";
int      dbr_open_count    = 0;
bool     dbr_new_result    = false;
int      dbr_result_seq    = 0;

//+------------------------------------------------------------------+
//| Internal: read one key from the status file                       |
//+------------------------------------------------------------------+
string DbrReadKey(const string body, const string key)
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


//+------------------------------------------------------------------+
//| Public: refresh shared state                                      |
//+------------------------------------------------------------------+
bool DBridgePoll()
{
   dbr_new_result = false;

   if(!FileIsExist(DBR_STS_FILE, FILE_COMMON))
   {
      dbr_state = "offline";
      return false;
   }

   int handle = FileOpen(DBR_STS_FILE,
                         FILE_READ | FILE_TXT | FILE_ANSI | FILE_COMMON);
   if(handle == INVALID_HANDLE)
      return false;

   string body = "";
   while(!FileIsEnding(handle))
      body += FileReadString(handle) + "\n";
   FileClose(handle);

   if(StringLen(body) == 0)
      return false;

   dbr_state = DbrReadKey(body, "state");
   dbr_message = DbrReadKey(body, "message");
   dbr_balance = DbrReadKey(body, "balance");
   dbr_open_count = (int)StringToInteger(DbrReadKey(body, "open"));

   int incoming = (int)StringToInteger(DbrReadKey(body, "result_seq"));
   if(incoming > dbr_seen_result && StringLen(dbr_message) > 0)
   {
      dbr_seen_result = incoming;
      dbr_result_seq = incoming;
      dbr_new_result = true;
   }

   return true;
}


//+------------------------------------------------------------------+
//| Public: check the connector is present                            |
//+------------------------------------------------------------------+
bool DBridgeInit()
{
   if(!FileIsExist(DBR_STS_FILE, FILE_COMMON))
   {
      Print("D-Bridge: connector not found. Attach D_Bridge_Connector EA.");
      return false;
   }

   return DBridgePoll();
}


//+------------------------------------------------------------------+
//| Public: place a Rise/Fall contract                               |
//|                                                                  |
//| contract_type: "CALL" (Rise) or "PUT" (Fall)                      |
//| stake:         amount to risk                                     |
//| minutes:       expiry in minutes                                  |
//|                                                                  |
//| Returns true when the request was handed to the connector. The    |
//| actual result arrives later through DBridgePoll().                |
//+------------------------------------------------------------------+
bool DBridgeTrade(const string contract_type, const double stake,
                  const int minutes, const string symbol = "")
{
   string wanted = contract_type;
   StringToUpper(wanted);

   if(wanted != "CALL" && wanted != "PUT")
   {
      Print("D-Bridge: contract type must be CALL or PUT, got ", contract_type);
      return false;
   }

   if(stake <= 0.0 || minutes < 1)
   {
      Print("D-Bridge: stake must be > 0 and duration >= 1 minute.");
      return false;
   }

   if(!FileIsExist(DBR_STS_FILE, FILE_COMMON))
   {
      Print("D-Bridge: connector is not running. Signal not sent.");
      return false;
   }

   // Increment locally: the connector acts on any seq above the last it saw.
   dbr_sent_seq++;

   string target = symbol;
   if(StringLen(target) == 0)
      target = _Symbol;

   int handle = FileOpen(DBR_REQ_FILE,
                         FILE_WRITE | FILE_TXT | FILE_ANSI | FILE_COMMON);
   if(handle == INVALID_HANDLE)
   {
      Print("D-Bridge: cannot write request (error ", GetLastError(), ").");
      return false;
   }

   FileWriteString(handle, "seq=" + IntegerToString(dbr_sent_seq) + "\n");
   FileWriteString(handle, "symbol=" + target + "\n");
   FileWriteString(handle, "type=" + wanted + "\n");
   FileWriteString(handle, "stake=" + DoubleToString(stake, 2) + "\n");
   FileWriteString(handle, "duration=" + IntegerToString(minutes) + "\n");
   FileClose(handle);

   dbr_contract_type = wanted;
   dbr_stake = stake;
   dbr_duration = minutes;
   dbr_symbol = target;

   Print("D-Bridge: ", wanted, " ", target, " ", DoubleToString(stake, 2),
         " for ", minutes, " min queued.");
   return true;
}


//+------------------------------------------------------------------+
//| Public accessors                                                 |
//+------------------------------------------------------------------+
bool   DBridgeHasNewResult()  { return dbr_new_result; }
string DBridgeLastMessage()   { return dbr_message; }
string DBridgeState()         { return dbr_state; }
string DBridgeBalance()       { return dbr_balance; }
int    DBridgeOpenCount()     { return dbr_open_count; }
bool   DBridgeConnected()     { return dbr_state == "ready"; }
int    DBridgeResultSeq()     { return dbr_result_seq; }


