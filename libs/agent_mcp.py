"""Local stdio MCP adapter for project-scoped annotation tools."""
import hashlib
import json
import os
import sys
import time
import uuid
from PyQt5.QtCore import QCoreApplication
from PyQt5.QtNetwork import QLocalSocket


def endpoint():
    profile=os.path.normcase(os.path.realpath(os.path.expanduser('~')))
    return 'LabelImg2-Agent-'+hashlib.sha256(profile.encode()).hexdigest()[:24]


def obj(props, required=()):
    return dict(type='object',properties=props,required=list(required),additionalProperties=False)


STR={'type':'string'}
NUM={'type':'number'}
BRIDGE_ID = uuid.uuid4().hex
CLASS_NAME = dict(STR, description='Preferred: exact allowed project name, case sensitive. If also supplying class_id they must agree.')
BOX=obj(dict(class_name=CLASS_NAME,class_id={'type':'integer','minimum':0},cx=NUM,cy=NUM,w=NUM,h=NUM,angle_deg=NUM),
        ['cx','cy','w','h'])
BOX['anyOf'] = [{'required': ['class_name']}, {'required': ['class_id']}]
OLD_BOX_ID = {'type': 'integer', 'minimum': 1, 'maximum': 2000}
PATCH_OPERATION = obj(dict(op={'type': 'string', 'enum': ['add', 'delete', 'update']},
                           box_id=OLD_BOX_ID, class_name=CLASS_NAME, class_id={'type': 'integer', 'minimum': 0}, box=BOX), ['op'])
SUBMISSION_TOOLS = ('submit_and_next', 'edit_labels_and_next', 'patch_labels_and_next')
TOOLS={
    'list_images':('List candidate images in the authorized project without locking or opening them. '
                   'Use folder (project-relative), contains (filename substring), unlabeled_only or staged_only. '
                   'Continue with next_offset until null; an empty page can still have a next offset.',
                   obj(dict(folder=STR,contains=STR,unlabeled_only={'type':'boolean'},
                            staged_only={'type':'boolean'},offset={'type':'integer','minimum':0},
                            limit={'type':'integer','minimum':1,'maximum':200}))),
    'inspect_image':('Read one candidate image to decide whether to include it. Use the exact relative '
                     'image path returned by list_images. Does not lock, submit, or move either canvas.',
                     obj(dict(image=STR), ['image'])),
    'preview_box':('Show ONE detected box immediately on the current LabelImg2 canvas. Call as soon as '
                   'you locate each target, before looking for the next. Use a per-image box_id (1..2000); '
                   'repeat the same ID to correct it. Live preview only: does not save or advance. '
                   'Use original oriented image pixels and clockwise degrees. Previewing does not save boxes.',
                   obj(dict(task_id=STR,image_token=STR,image_revision=STR,
                            box_id={'type':'integer','minimum':1,'maximum':2000},box=BOX),
                       ['task_id','image_token','image_revision','box_id','box'])),
    'start_task':('Supply instructions and either images (exact relative paths from list_images), '
                  'use_staged:true (UI right-click selection), count, or all_remaining:true. '
                  'For several independently running tasks, prefer list_tasks and claim_task. '
                  'Use resume_task_id alone to resume. Ordinary tasks skip existing labels; '
                  'the separately staged rework list starts directly and offers the original boxes.',
                  obj(dict(instructions=STR,count={'type':'integer','minimum':1},all_remaining={'type':'boolean'},
                           images={'type':'array','items':STR,'minItems':1,'maxItems':10000},
                           use_staged={'type':'boolean'},classes={'type':'array','items':STR},resume_task_id=STR))),
    'submit_and_next':('Submit the issued image exactly once and receive the next image. Geometry in original '
                       'oriented image pixels, clockwise angle_deg. Use exact class IDs. '
                       'annotated requires boxes; empty means confirmed background; review requires reason and writes no label. '
                       'This replaces the entire label on rework; use patch_labels_and_next for partial changes.',
                       obj(dict(task_id=STR,image_token=STR,image_revision=STR,outcome={'enum':['annotated','empty','review']},
                                boxes={'type':'array','maxItems':2000,'items':BOX},reason=STR),
                           ['task_id','image_token','image_revision','outcome'])),
    'edit_labels_and_next':(
        'Edit an existing label for the issued image in an authorized rework task, then get the next image. '
        'Only use when the user requests partial edits. Read previous_annotations first. '
        'append keeps every existing box, adding only the supplied new boxes (boxes=[] leaves the label unchanged). '
        'replace_classes removes ALL old boxes for exact class_names or class_ids and adds the supplied final replacements; '
        'old boxes of other classes stay as-is. Replacement boxes may use any allowed class, including a new class '
        'for a class rename. For replace_classes, boxes=[] removes those classes; do this only if explicitly requested. '
        'Do not include retained old boxes. Use exact class IDs and original oriented pixels, clockwise angle_deg.',
        obj(dict(task_id=STR,image_token=STR,image_revision=STR,
                 mode={'type':'string','enum':['append','replace_classes']},
                 class_names={'type':'array','minItems':1,'uniqueItems':True,'items':CLASS_NAME},
                 class_ids={'type':'array','minItems':1,'uniqueItems':True,
                            'items':{'type':'integer','minimum':0}},
                 boxes={'type':'array','maxItems':2000,'items':BOX}),
            ['task_id','image_token','image_revision','mode','boxes'])),
    'patch_labels_and_next': (
        'Apply individual edits to the authorized existing label for this issued rework image and get the next image. '
        'Read box_id from previous_annotations for this exact image revision. Submit all operations once. '
        'add supplies a new full box. delete supplies only the old box_id. update supplies the old box_id plus '
        'either class_name or class_id alone (keep the geometry) or a full replacement box (class and original oriented pixels, '
        'clockwise angle_deg). Do not submit multiple operations for the same old box or resend unchanged boxes. '
        'Use operations=[] to keep a checked image unchanged and advance. Use submit_and_next with outcome=review '
        'and a reason if unable to verify. Changes are counted only after saving; a class change is one update.',
        obj(dict(task_id=STR, image_token=STR, image_revision=STR,
                 operations={'type': 'array', 'maxItems': 2000, 'items': PATCH_OPERATION}),
            ['task_id', 'image_token', 'image_revision', 'operations'])),
    'list_tasks':('List task tabs the user created in this project, with IDs, names, modes, states, and progress. '
                  'Do not pick a task other than the one the user told you to work on.',
                  obj({})),
    'claim_task':('Claim a queued task by its exact returned ID and receive its first image. Each task has one '
                  'owner; use a separate MCP connection for each simultaneous agent. '
                  'A repeat by the same owner returns the current image without taking another task. '
                  'Optional instructions and classes refine this task before the first claim.',
                  obj(dict(task_id=STR,worker_name={'type':'string','maxLength':60},
                           instructions=STR,classes={'type':'array','items':STR}), ['task_id'])),
    'current_task_image':('For the owning MCP connection, recover the current image of a claimed task, '
                          'or fetch the next available frame after continuation_required. '
                          'Never sends images owned by another agent.',
                          obj(dict(task_id=STR), ['task_id'])),
    'task_status':('Read project classes and saved progress, including review filenames. No writes or image navigation.',
                   obj(dict(task_id=STR))),
    'request_rework':(
        'Only when the user explicitly requests rework, start a retry with corrected rules. '
        'With task_id, use scope=completed (default), scope=all for the entire original batch, '
        'or exact images from that task. Use use_staged:true instead for the human-selected rework list. '
        'Returns the first frame immediately. No labels change until you submit the rework. '
        'Never instruct the user to delete original labels.',
        obj(dict(task_id=STR,use_staged={'type':'boolean'},instructions=STR,
                 scope={'enum':['completed','all'], 'type':'string'},
                 images={'type':'array','items':STR,'minItems':1,'maxItems':10000},
                 classes={'type':'array','items':STR}), ['instructions'])),
    'start_rework':(
        'Compatibility call to get the current frame of an already active rework task. '
        'Starting rework is handled directly by request_rework or by claiming the staged rework list. '
        'Not needed when an image has already been returned. Does not restart a stopped task.',
        obj(dict(rework_id=STR), ['rework_id'])),
}
VERSIONS=('2025-11-25','2025-06-18','2025-03-26','2024-11-05')


def request_gui(name,args,*,timeout=60):
    socket=QLocalSocket()
    socket.connectToServer(endpoint())
    if not socket.waitForConnected(min(2500,int(timeout*1000))):
        raise ValueError('Open the image project in LabelImg2 and enable Settings > Agent access (MCP).')
    wire=json.dumps([name,args,BRIDGE_ID],allow_nan=False).encode()+b'\n'
    if len(wire)>1024*1024:
        raise ValueError('Request too large')
    socket.write(wire)
    data=bytearray()
    deadline=time.monotonic()+timeout
    while b'\n' not in data:
        if not socket.bytesAvailable() and not socket.waitForReadyRead(max(1,int((deadline-time.monotonic())*1000))):
            if not socket.bytesAvailable():
                raise ValueError('LabelImg2 disconnected or timed out. Use task_status before retrying.')
        data.extend(bytes(socket.readAll()))
        if len(data)>16*1024*1024 or time.monotonic()>deadline:
            raise ValueError('Response exceeded limit')
    answer=json.loads(data)
    if 'error' in answer:
        raise ValueError(answer['error'])
    return answer['content']


def serve(instream=None,outstream=None,call=request_gui):
    app=QCoreApplication.instance() or QCoreApplication([])
    instream=instream or sys.stdin.buffer
    outstream=outstream or sys.stdout.buffer
    opened_tasks=False
    for raw in instream:
        id_=None
        try:
            msg=json.loads(raw)
            if not isinstance(msg,dict) or msg.get('jsonrpc')!='2.0':
                raise ValueError('Invalid request')
            if 'id' not in msg:
                continue
            id_=msg['id']
            method=msg.get('method')
            params=msg.get('params',{})
            if method=='initialize':
                from .version import __version__
                ver=params.get('protocolVersion')
                result=dict(protocolVersion=ver if ver in VERSIONS else VERSIONS[0],
                            capabilities={'tools':{}},serverInfo=dict(name='labelimg2',version=__version__),
                            instructions='Follow user task instructions. For a task tab the user created, call list_tasks, '
                            'then claim_task for the exact task ID assigned to you. Do not claim another task. '
                            'To pick images, call list_images; '
                            'use inspect_image when the filter depends on visual contents, then pass selected '
                            'relative paths to start_task. Use use_staged:true for the human\'s file-list selection. '
                            'Prefer exact class_name on boxes; class_id remains supported. Never guess class IDs. '
                            'For live annotation, call preview_box '
                            'immediately for each target as you identify it; do not wait until the image is done. '
                            'For new labels or full rework, use submit_and_next with all final boxes (previews are not saved). '
                            'For partial rework, prefer patch_labels_and_next; use box_id from previous_annotations '
                            'and submit all operations for each image once. Do not resend unchanged boxes. '
                                         'Do not resume a task the user stopped without permission. '
                                         'Use request_rework only when the user explicitly asks to redo saved labels. '
                                         'Rework returns the first image directly; do not wait for another approval. '
                                         'Never invent empty images.')
            elif method=='ping':
                result={}
            elif method=='tools/list':
                result={'tools':[dict(name=k,description=v[0],inputSchema=v[1]) for k,v in TOOLS.items()]}
            elif method=='tools/call':
                name=params.get('name')
                args=params.get('arguments',{})
                if name not in TOOLS or not isinstance(args,dict):
                    raise ValueError('Unknown tool or invalid arguments')
                schema=TOOLS[name][1]
                if set(args)-schema['properties'].keys() or set(schema['required'])-args.keys():
                    raise ValueError('Unknown or missing arguments')
                try:
                    if name in ('claim_task','start_task','request_rework'):
                        opened_tasks=True
                    result={'content':call(name,args)}
                except Exception as exc:
                    result={'isError':True,'content':[dict(type='text',text=str(exc))]}
            else:
                raise NotImplementedError('Unknown method')
            reply=dict(jsonrpc='2.0',id=id_,result=result)
        except Exception as exc:
            code=-32700 if isinstance(exc,json.JSONDecodeError) else -32601 if isinstance(exc,NotImplementedError) else -32602
            reply=dict(jsonrpc='2.0',id=id_,error=dict(code=code,message=str(exc)))
        try:
            outstream.write(json.dumps(reply,ensure_ascii=True).encode()+b'\n')
            outstream.flush()
        except BrokenPipeError:
            break
    if opened_tasks and call is request_gui:
        try:
            request_gui('_disconnect_managed_worker',{},timeout=.7)
        except (ValueError,OSError):
            pass  # The authorized GUI may already be closed.
    return 0
