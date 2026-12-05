"""Loopback-only deterministic Anthropic wire fixture. Never proxies upstream."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def json_response(self, status, value):
        data=json.dumps(value).encode();self.send_response(status)
        self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)))
        self.end_headers();self.wfile.write(data)
    def do_GET(self):
        if self.path=='/health':self.json_response(200,{'fixture':True})
        else:self.json_response(404,{'error':{'type':'not_found_error','message':'Offline fixture only'}})
    def do_POST(self):
        length=int(self.headers.get('Content-Length','0'))
        if not 0<length<=2_000_000:
            self.json_response(413,{'error':{'type':'invalid_request_error','message':'Fixture request limit'}});return
        try:body=json.loads(self.rfile.read(length))
        except ValueError:self.json_response(400,{'error':{'type':'invalid_request_error','message':'Invalid JSON'}});return
        if self.path.endswith('/messages/count_tokens'):
            self.json_response(200,{'input_tokens':20});return
        if not self.path.split('?')[0].endswith('/messages'):
            self.json_response(404,{'error':{'type':'not_found_error','message':'Fixture route only'}});return
        messages=body.get('messages',[])
        result_count=sum(1 for m in messages if isinstance(m,dict) and isinstance(m.get('content'),list) for c in m['content'] if isinstance(c,dict) and c.get('type')=='tool_result')
        import hashlib
        from pathlib import Path
        names=[t.get('name') for t in body.get('tools',[]) if isinstance(t,dict)]
        Path('/tmp/advertised-tools.json').write_text(json.dumps(names))
        def decoded_result(index):
            target='toolu_project_'+str(index)
            values=[c.get('content') for m in messages if isinstance(m,dict) and isinstance(m.get('content'),list) for c in m['content'] if isinstance(c,dict) and c.get('type')=='tool_result' and c.get('tool_use_id')==target]
            def find(value,depth=0):
                if depth>8:return None
                if isinstance(value,dict):
                    if value.get('path')=='main.py' and isinstance(value.get('sha256'),str):return value
                    for child in value.values():
                        found=find(child,depth+1)
                        if found:return found
                elif isinstance(value,list):
                    for child in value:
                        found=find(child,depth+1)
                        if found:return found
                elif isinstance(value,str):
                    try:return find(json.loads(value),depth+1)
                    except (ValueError,RecursionError):pass
                return None
            return find(values)
        read=decoded_result(1);edit=decoded_result(2)
        if result_count>=1 and self.path.startswith('/allow'):
            if not read or not isinstance(read.get('text'),str) or hashlib.sha256(read['text'].encode()).hexdigest()!=read['sha256']:
                self.json_response(400,{'error':{'type':'invalid_request_error','message':'Fixture needs actual verified Read result'}});return
        if result_count>=2 and self.path.startswith('/allow'):
            if not edit or edit.get('before_sha256')!=read['sha256']:
                self.json_response(400,{'error':{'type':'invalid_request_error','message':'Fixture needs actual Edit result'}});return

        steps=[('mcp__project__Read',{'path':'main.py','offset':0,'limit':100}),
               ('mcp__project__Edit',{'path':'main.py','expected_sha256':read['sha256'] if read else '0'*64,'old':'old','new':'edited'}),
               ('mcp__project__Write',{'path':'main.py','expected_sha256':edit['sha256'] if edit else '0'*64,'text':'print("written")\n'})]
        if self.path.startswith('/builtin-read'):
            steps=[('Read',{'file_path':'/home/unicore/.claude/fixture-credential.json'})]
        elif self.path.startswith('/builtin'):
            steps=[('Bash',{'command':'printf forbidden > /tmp/forbidden-native-marker'})]
        elif self.path.startswith('/unknown'):
            steps=[('mcp__project__Export',{})]
        elif self.path.startswith('/deny') or self.path.startswith('/cancel'):
            steps=steps[:1]
        tool=result_count<len(steps)
        if tool:
            name,arguments=steps[result_count]
            block={'type':'tool_use','id':'toolu_project_'+str(result_count+1),'name':name,'input':arguments}
        else:block={'type':'text','text':'UNICORE_OFFLINE_PROJECT_FIXTURE_DONE'}
        message={'id':'msg_unicore_fixture','type':'message','role':'assistant','model':body.get('model','fixture-model'),'content':[block],'stop_reason':'tool_use' if tool else 'end_turn','stop_sequence':None,'usage':{'input_tokens':20,'output_tokens':10}}
        if not body.get('stream'):self.json_response(200,message);return
        self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Cache-Control','no-cache');self.end_headers()
        def emit(kind,data):self.wfile.write(('event: '+kind+'\ndata: '+json.dumps(data)+'\n\n').encode());self.wfile.flush()
        try:
            emit('message_start',{'type':'message_start','message':{**message,'content':[],'stop_reason':None,'usage':{'input_tokens':20,'output_tokens':0}}})
            start={**block,'input':{}} if tool else {'type':'text','text':''}
            emit('content_block_start',{'type':'content_block_start','index':0,'content_block':start})
            delta={'type':'input_json_delta','partial_json':json.dumps(block['input'])} if tool else {'type':'text_delta','text':block['text']}
            emit('content_block_delta',{'type':'content_block_delta','index':0,'delta':delta})
            emit('content_block_stop',{'type':'content_block_stop','index':0})
            emit('message_delta',{'type':'message_delta','delta':{'stop_reason':message['stop_reason'],'stop_sequence':None},'usage':{'output_tokens':10}})
            emit('message_stop',{'type':'message_stop'})
        except (BrokenPipeError,ConnectionResetError):pass

if __name__=='__main__':
    ThreadingHTTPServer(('127.0.0.1',18080),Handler).serve_forever()
