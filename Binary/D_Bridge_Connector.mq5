//+------------------------------------------------------------------+
//|                                         D_Bridge_Connector.mq5   |
//|   D-Bridge connector (Expert Advisor half)                        |
//|                                                                  |
//|   Indicators cannot call WebRequest, so the visible panel writes   |
//|   its request to the shared common folder and this EA performs the |
//|   network call. It also republishes connection state and balance   |
//|   so the panel can display them.                                  |
//|                                                                  |
//|   Attach ONE copy to any single chart and leave it running.        |
//|   Its chart does not matter; it only relays.                       |
//|                                                                  |
//|   Setup:                                                          |
//|   1. Tools > Options > Expert Advisors > tick "Allow WebRequest    |
//|      for listed URL" and add:  http://127.0.0.1:8765               |
//|   2. Paste the TOKEN from the D-Bridge terminal into ApiToken.     |
//|   3. Allow Algo Trading. Keep this EA attached at all times.       |
//+------------------------------------------------------------------+
#property copyright "D-Bridge"
#property version   "1.00"
#property description "Relays panel requests to the D-Bridge API. Required by D_Bridge_Panel."

input string ApiBaseUrl  = "http://127.0.0.1:8765";  // D-Bridge address
input string ApiToken    = "";                        // TOKEN from the D-Bridge terminal
input int    TimeoutMs   = 5000;                      // Request timeout (ms)
input int    PollSeconds = 1;                         // How often to check for requests

#define REQ_FILE  "dbridge_request.txt"
#define STS_FILE  "dbridge_status.txt"

int    g_last_seq    = 0;
string g_last_state  = "";
long   g_last_poll   = 0;
int    g_tick_count  = 0;

// Status refreshes cost three WebRequest calls each, and MQL5 throttles those
// per minute. Poll the bridge every few seconds rather than every tick.
#define STATUS_EVERY_N_TICKS  5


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
      return false;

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
      return false;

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
   if(status == 403) return "HTTP 403: token rejected.";
   if(status == 409) return "HTTP 409: trading not armed in D-Bridge.";
   if(status == 502) return "HTTP 502: Deriv rejected the contract.";
   if(status == 504) return "HTTP 504: no answer from Deriv.";

   return "HTTP " + IntegerToString(status);
}


//+------------------------------------------------------------------+
//| Shared status state                                              |
//|                                                                  |
//| The last result is carried forward on every write. A later        |
//| "ready" refresh must never erase a settlement the caller has not  |
//| read yet, so readers compare result_seq rather than state.        |
//+------------------------------------------------------------------+
int    g_result_seq   = 0;
string g_result_text  = "";
string g_open_count   = "";
string g_balance_text = "";

void WriteStatus(const string state)
{
   int handle = FileOpen(STS_FILE, FILE_WRITE | FILE_TXT | FILE_ANSI | FILE_COMMON);
   if(handle == INVALID_HANDLE)
      return;

   FileWriteString(handle, "state=" + state + "\n");
   FileWriteString(handle, "seq=" + IntegerToString(g_last_seq) + "\n");
   FileWriteString(handle, "result_seq=" + IntegerToString(g_result_seq) + "\n");
   FileWriteString(handle, "message=" + g_result_text + "\n");
   FileWriteString(handle, "open=" + g_open_count + "\n");
   FileWriteString(handle, "balance=" + g_balance_text + "\n");
   FileClose(handle);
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


bool ReadRequest(string &symbol, string &contract_type, double &stake,
                 int &duration, int &seq)
{
   if(!FileIsExist(REQ_FILE, FILE_COMMON))
      return false;

   int handle = FileOpen(REQ_FILE, FILE_READ | FILE_TXT | FILE_ANSI | FILE_COMMON);
   if(handle == INVALID_HANDLE)
      return false;

   string body = "";
   while(!FileIsEnding(handle))
      body += FileReadString(handle) + "\n";
   FileClose(handle);

   if(StringLen(body) == 0)
      return false;

   seq = (int)StringToInteger(ReadKey(body, "seq"));
   symbol = ReadKey(body, "symbol");
   contract_type = ReadKey(body, "type");
   stake = StringToDouble(ReadKey(body, "stake"));
   duration = (int)StringToInteger(ReadKey(body, "duration"));

   return seq > 0 && StringLen(symbol) > 0;
}


//+------------------------------------------------------------------+
//| Place one contract                                               |
//+------------------------------------------------------------------+
void ProcessRequest(const string symbol, const string contract_type,
                    const double stake, const int duration, const int seq)
{
   g_last_seq = seq;
   g_result_seq = seq;

   if(contract_type != "CALL" && contract_type != "PUT")
   {
      g_result_text = "Unsupported contract type.";
      WriteStatus("error");
      return;
   }

   if(stake <= 0.0)
   {
      g_result_text = "Stake must be greater than zero.";
      WriteStatus("error");
      return;
   }

   // The id must be unique per request or the bridge's replay guard would
   // answer a second trade with the first one's stored result.
   string request_id = IntegerToString((long)ChartID()) + "-"
                       + IntegerToString((long)TimeCurrent()) + "-"
                       + IntegerToString(seq);

   string body = "{"
                 "\"symbol\":\"" + JsonEscape(symbol) + "\","
                 "\"contract_type\":\"" + contract_type + "\","
                 "\"stake\":" + DoubleToString(stake, 2) + ","
                 "\"duration\":" + IntegerToString(duration) + ","
                 "\"duration_unit\":\"m\","
                 "\"basis\":\"stake\","
                 "\"request_id\":\"" + request_id + "\","
                 "\"confirm\":true"
                 "}";

   string response;
   int status;
   bool reached = ApiRequest("POST", "/trade", body, response, status);

   if(!reached)
   {
      g_result_text = "D-Bridge not reachable. Check the allowed URL list "
                      "and that d_bridge.py is running.";
      WriteStatus("error");
      return;
   }

   if(status != 200)
   {
      g_result_text = DescribeFailure(status, response);
      WriteStatus("error");
      return;
   }

   string contract_id = JsonValue(response, "contract_id");
   string instrument  = JsonValue(response, "instrument");
   string payout      = JsonValue(response, "payout");
   string price       = JsonValue(response, "stake");

   g_result_text = contract_type + " " + instrument + "  "
                   + price + " -> " + payout;
   WriteStatus("result");

   Print("D-Bridge: opened ", contract_id, " ", contract_type, " ",
         instrument, " stake=", price, " payout=", payout);
}


//+------------------------------------------------------------------+
//| Publish connection state so callers can display it               |
//+------------------------------------------------------------------+
void PublishReady()
{
   string response;
   int status;

   if(!ApiRequest("GET", "/trade/api", "", response, status))
   {
      WriteStatus("offline");
      return;
   }

   if(status != 200)
   {
      g_result_text = DescribeFailure(status, response);
      WriteStatus("error");
      return;
   }

   string balance_response;
   int balance_status;
   if(ApiRequest("GET", "/balances", "", balance_response, balance_status)
      && balance_status == 200)
   {
      string value = JsonValue(balance_response, "balance");
      if(StringLen(value) > 0 && value != "null")
         g_balance_text = value;
   }

   string open_response;
   int open_status;
   if(ApiRequest("GET", "/trade/open", "", open_response, open_status)
      && open_status == 200)
   {
      string count = JsonValue(open_response, "count");
      if(StringLen(count) > 0)
         g_open_count = count;
   }

   WriteStatus("ready");
}


//+------------------------------------------------------------------+
//| Expert lifecycle                                                 |
//+------------------------------------------------------------------+
int OnInit()
{
   if(PollSeconds < 1)
   {
      Print("PollSeconds must be at least 1.");
      return INIT_PARAMETERS_INCORRECT;
   }

   if(StringLen(ApiToken) == 0)
      Print("D-Bridge connector: ApiToken is empty — trades will fail with "
            "HTTP 403 until it is filled in.");

   EventSetTimer(PollSeconds);

   PublishReady();

   Print("D-Bridge connector running. API: ", ApiBaseUrl);
   return INIT_SUCCEEDED;
}


void OnDeinit(const int reason)
{
   EventKillTimer();
   DeleteFile(REQ_FILE, FILE_COMMON);
   WriteStatus("offline");
}


void OnTimer()
{
   string symbol, contract_type;
   double stake;
   int duration, seq;

   // A pending request must be handled immediately — never behind a throttle.
   if(ReadRequest(symbol, contract_type, stake, duration, seq)
      && seq > g_last_seq)
   {
      ProcessRequest(symbol, contract_type, stake, duration, seq);
      return;
   }

   // Status refresh is three WebRequest calls, so it is throttled: running it
   // every tick would exhaust the terminal's per-minute request allowance and
   // silently break trading.
   g_tick_count++;
   if(g_tick_count % STATUS_EVERY_N_TICKS != 0)
      return;

   PublishReady();
}




