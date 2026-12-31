import http.client,re,ssl,os,sqlite3,json,urllib.request,urllib.error,time,secrets
from pathlib import Path
base=Path(os.environ.get("BOT_DATA_DIR","/data"))
os.umask(0o077)
HANDLES = {}
def load_game():
    db=sqlite3.connect((base/'game.sqlite').resolve().as_uri()+'?mode=rw',uri=True)
    HANDLES.clear()
    HANDLES.update(db.execute('SELECT name,username FROM participant_handles'))
    if not HANDLES or set(HANDLES)!={r[0] for r in db.execute('SELECT name FROM guests')}:
        raise SystemExit('Проверь список участников')
    return db

def matches(name,username):
    return name in HANDLES and HANDLES[name].lower()==(username or '').lower()

def verify_existing(db,api):
    with db:db.execute('DELETE FROM verified')
    for name,uid in db.execute('SELECT name,uid FROM guests WHERE uid IS NOT NULL').fetchall():
        try:
            chat=api('getChat',chat_id=uid)
        except (OSError,ValueError):
            print('Проверка отложена —',name)
            continue
        if chat.get('id')==uid and chat.get('type')=='private' and matches(name,chat.get('username')):
            with db:db.execute('INSERT OR REPLACE INTO verified VALUES(?,?)',(uid,name))
        else:print('Проверь привязку —',name)
    report=base/'Проверка.txt'
    with report.open('w',encoding='utf8') as out:
        print(time.strftime('%Y-%m-%d %H:%M:%S'),file=out)
        for n,i,v in db.execute('SELECT g.name,g.uid,v.uid FROM guests g LEFT JOIN verified v ON v.uid=g.uid AND v.name=g.name'):
            print(n, 'OK' if v else ('нет ID' if not i else 'не подтверждено'),file=out)
    print('Подтверждено аккаунтов' ,db.execute('SELECT count(*) FROM verified').fetchone()[0])

def identify(db,uid,username,code):
    with db:
        row=db.execute('SELECT name FROM guests WHERE uid=?',(uid,)).fetchone()
        if not row and code:
            candidate=db.execute('SELECT name FROM guests WHERE ticket=? AND uid IS NULL',(code,)).fetchone()
            if candidate and matches(candidate[0],username):
                db.execute('UPDATE guests SET uid=? WHERE name=? AND uid IS NULL',(uid,candidate[0]))
                row=db.execute('SELECT name FROM guests WHERE uid=?',(uid,)).fetchone()
        if not row or not matches(row[0],username):
            db.execute('DELETE FROM verified WHERE uid=?',(uid,))
            return False
        db.execute('INSERT OR REPLACE INTO verified VALUES(?,?)',(uid,row[0]))
        return True

def reply(db,m):
    ch=m.get('chat',{})
    uid=m.get('from',{}).get('id')
    if not uid or ch.get('type')!='private' or uid!=ch.get('id'):return
    row=db.execute('SELECT target,name FROM guests JOIN verified USING(uid,name) WHERE uid=?',(uid,)).fetchone()
    if row and matches(row[1],m['from'].get('username')):return row[0]
    return 'Проверь аккаунт и личное приглашение.'
def prepare(db):
    stage_tables(db)
    db.execute('CREATE TABLE IF NOT EXISTS album_parts(uid INTEGER,album TEXT,mid INTEGER,stamp REAL,part TEXT,PRIMARY KEY(uid,album,mid))')
    with db:
        db.execute('CREATE TEMP TABLE IF NOT EXISTS verified(uid INTEGER PRIMARY KEY,name TEXT UNIQUE)')
        db.execute('CREATE TABLE IF NOT EXISTS calls(code TEXT PRIMARY KEY, asker INTEGER, subject TEXT, until INTEGER)')
        db.execute('CREATE TABLE IF NOT EXISTS inbox(uid INTEGER, msg INTEGER, code TEXT, PRIMARY KEY(uid,msg))')
        db.execute('CREATE TABLE IF NOT EXISTS groups_map(uid INTEGER, album TEXT, code TEXT, until INTEGER, PRIMARY KEY(uid,album))')
        db.execute('CREATE TABLE IF NOT EXISTS processed(num INTEGER PRIMARY KEY, until INTEGER)')
        cleanup(db)

def cleanup(db):
    now=int(time.time())
    for table in ('calls','groups_map','processed'):
        db.execute('DELETE FROM '+table+' WHERE until<=?',(now,))
    db.execute('DELETE FROM inbox WHERE code NOT IN (SELECT code FROM calls)')
    for table in ('requests','albums'):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone():
            db.execute('DELETE FROM '+table+' WHERE expires<=?',(now,))

def diagnostic(event):
    entry=time.strftime('%H:%M:%S ')+event
    print(entry,flush=True)
    try:
        with (base/'status.log').open('a',encoding='utf8') as out:print(entry,file=out)
    except OSError:pass

def queue_album(db,m):
    uid=m.get('from',{}).get('id')
    if not uid or m.get('chat',{}).get('type')!='private' or m['chat']['id']!=uid:
        return
    part=dict(username=m['from'].get('username'),parent=m.get('reply_to_message',{}).get('message_id'),
              photo=m['photo'][-1]['file_id'] if m.get('photo') else None,caption=m.get('caption',''))
    db.execute('INSERT OR IGNORE INTO album_parts VALUES(?,?,?,?,?)',
               (uid,m['media_group_id'],m['message_id'],time.time(),json.dumps(part)))

def flush_albums(db,api):
    # Telegram has no end-of-album event. Wait for a quiet polling interval.
    ready=db.execute('SELECT uid,album FROM album_parts GROUP BY uid,album HAVING max(stamp)<=?',
                     (time.time()-1.5,)).fetchall()
    for uid,album in ready:
        parts=[json.loads(r[0]) for r in db.execute(
            'SELECT part FROM album_parts WHERE uid=? AND album=? ORDER BY mid',(uid,album))]
        parents={p['parent'] for p in parts if p['parent']}
        try:
            if len(parents)!=1 or len(parts)>10 or not all(p['photo'] for p in parts):
                api('sendMessage',chat_id=uid,text='Альбом не отправлен. Ответь на один запрос группой до 10 фотографий.')
                continue
            message={'from':dict(id=uid,username=parts[0]['username']), 'chat':dict(id=uid,type='private'),
                     'reply_to_message':dict(message_id=parents.pop()),'photos':parts}
            dispatch(db,{'message':message},api)
        except (OSError,ValueError,KeyError,http.client.HTTPException) as exc:
            diagnostic('Не удалось подтвердить доставку альбома '+type(exc).__name__)
            api('sendMessage',chat_id=uid,text='Не удалось подтвердить доставку альбома.')
        finally:
            with db:
                db.execute('DELETE FROM album_parts WHERE uid=? AND album=?',(uid,album))

CATEGORIES=('🕵️ Верю каждому слову','😂 Самое смешное','🤯 Самая ебанутая теория')
HINTS=('Насколько убедительно доказана теория?', 'Насколько сильно ты смеялся или смеялась?',
       'Насколько безумно и при этом ловко связаны улики? 5 — как вообще можно было это связать?!')

def stage_tables(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS stage_revision(revision INTEGER);
    INSERT INTO stage_revision SELECT 0 WHERE NOT EXISTS(SELECT 1 FROM stage_revision);
    CREATE TABLE IF NOT EXISTS late(uid INTEGER PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS vote_edit(pos INTEGER,voter INTEGER,rev INTEGER,draft TEXT,PRIMARY KEY(pos,voter));
    CREATE TABLE IF NOT EXISTS host_panel(pos INTEGER PRIMARY KEY,msg INTEGER,note TEXT);
    CREATE TABLE IF NOT EXISTS lineup(pos INTEGER PRIMARY KEY, speaker INTEGER UNIQUE);
    CREATE TABLE IF NOT EXISTS stage_state(id INTEGER PRIMARY KEY CHECK(id=1), current INTEGER);
    INSERT OR IGNORE INTO stage_state VALUES(1,0);
    CREATE TABLE IF NOT EXISTS ratings(pos INTEGER,voter INTEGER,scores TEXT,PRIMARY KEY(pos,voter));
    CREATE TABLE IF NOT EXISTS totals(pos INTEGER PRIMARY KEY,n INTEGER,a INTEGER,b INTEGER,c INTEGER);
    """)

def stage(db,api,m,uid,cb,send,ack,button):
    command=(m.get('text') or '').split('@')[0].strip()
    data=cb.get('data','')
    if not (data.startswith('show:') if cb else command in ('/stage','/vote','/results')):
        return False
    def tell(text):
        if cb:ack(text)
        else:send(uid,text)
        return True
    people=dict(db.execute('SELECT uid,name FROM guests'))
    try:
        roles=json.loads((base/'stage.json').read_text(encoding='utf8'))
        by_handle={HANDLES[n].lower():u for u,n in people.items()}
        admin=by_handle[roles['host'].lower()]
    except (OSError,ValueError,KeyError,AttributeError,TypeError):
        return tell('Проверь настройки очереди.')
    if uid not in people:return tell('Только для участников игры.')
    active={r[0] for r in db.execute('SELECT uid FROM verified')}
    current=db.execute('SELECT current FROM stage_state').fetchone()[0]
    queue=[r[0] for r in db.execute('SELECT speaker FROM lineup ORDER BY pos')]
    if queue and set(queue)!=set(people):return tell('Изменился состав игры. Проверь очередь.')
    if current==0 and uid==admin and (data.startswith('show:late:') or data in ('show:edit','show:build') or (not queue and command=='/stage' and not cb)):
        if len(people)!=10 or None in people:
            return tell('Для очереди нужны все 10 подключённых участников.')
        ids=sorted(people,key=people.get)
        if data and (data.startswith('show:late:') or data=='show:edit'):
            with db:
                db.execute('DELETE FROM lineup')
                db.execute('UPDATE stage_revision SET revision=revision+1')
                if data.startswith('show:late:'):
                    index=data.split(':')[-1]
                    if index not in map(str,range(len(ids))):return tell('Открой /stage')
                    selected=ids[int(index)]
                    if not db.execute('DELETE FROM late WHERE uid=?',(selected,)).rowcount:
                        db.execute('INSERT INTO late VALUES(?)',(selected,))
            queue=[]
        late={r[0] for r in db.execute('SELECT uid FROM late')}
        if data!='show:build':
            rows=[button(('✅ ' if u in late else '▫️ ')+people[u],f'show:late:{i}') for i,u in enumerate(ids)]
            markup={'inline_keyboard':[rows[i:i+2] for i in range(0,len(rows),2)]+[[button('🎲 Составить очередь','show:build')]]}
            prompt='Кто опоздает? Отметь имена. Повторное нажатие снимает отметку. Если все на месте, сразу составь очередь. Уведомления пока не отправятся.'
            if cb:
                ack('Выбор опоздавших')
                api('editMessageText',chat_id=uid,message_id=m['message_id'],text=prompt,reply_markup=markup)
            else:send(uid,prompt,reply_markup=markup)
            return True
        if not queue:
            delayed={u for u,n in db.execute('SELECT uid,target FROM guests') if n in {people[v] for v in late}}
            queue=ids[:]
            secrets.SystemRandom().shuffle(queue)
            queue.sort(key=lambda u:2 if u in late else 1 if u in delayed else 0)
            with db:db.executemany('INSERT INTO lineup VALUES(?,?)',enumerate(queue,1))
    count=len(queue)
    revision=db.execute('SELECT revision FROM stage_revision').fetchone()[0]
    live=0<current<=count
    speaker=queue[current-1] if live else None
    def kb(rows):return {'inline_keyboard':rows}
    def panel(note='',update=False):
        previous=db.execute('SELECT msg,note FROM host_panel WHERE pos=?',(current,)).fetchone()
        if update and not previous:return
        if previous:note=previous[1]
        lines=['🎤 Очередь выступлений']
        for i,u in enumerate(queue,1):
            lines.append(('🎙 ' if i==current else '✓ ' if i<current else '')+f'{i}. {people[u]}')
        if live:
            n=db.execute('SELECT count(*) FROM ratings WHERE pos=? AND length(scores)=3',(current,)).fetchone()[0]
            left=count-1-n
            lines.append(f'\n🗳 Проголосовали {n} из {count-1}')
            if left:lines.append(f'Осталось — {left}. При переходе голосование закроется.')
            else:lines.append('✅ Все проголосовали! '+('Можно переходить дальше.' if current<count else 'Можно подводить итоги.'))
        if note:lines.append(note)
        rows=[]
        if current<count:
            rows.append([button('▶️ '+('Начать' if not current else 'Дальше')+' · '+people[queue[current]],f'show:next:{current}:{revision}')])
        elif live:rows.append([button('🏁 Завершить и подвести итоги',f'show:next:{current}:{revision}')])
        else:rows.append([button('🏆 Итоги','show:results')])
        if not current:rows.append([button('Изменить опоздавших','show:edit')])
        if live:rows.append([button('↻ Проверить число голосов','show:refresh')])
        body='\n'.join(lines)
        if update:
            api('editMessageText',chat_id=admin,message_id=previous[0],text=body,reply_markup=kb(rows))
        else:
            sent=send(admin,body,reply_markup=kb(rows))
            if live:
                with db:db.execute('INSERT OR REPLACE INTO host_panel VALUES(?,?,?)',(current,sent['message_id'],note))
    def progress(v):
        draft=db.execute('SELECT rev,draft FROM vote_edit WHERE pos=? AND voter=?',(current,v)).fetchone()
        if draft and draft[1] is not None:return draft[1],draft[0],True
        row=db.execute('SELECT scores FROM ratings WHERE pos=? AND voter=?',(current,v)).fetchone()
        return row[0] if row else '',draft[0] if draft else 0,False
    def rate_key(s,rev,x):
        return f'show:rate:{current}:{len(s)}:{x}'+(f':{rev}' if rev else '')
    def ballot(v,edit=False):
        s,rev,editing=progress(v)
        text=f'🎤 {current}/{count} · Выступает {people[speaker]}\n\n'
        rows=[]
        if len(s)<3:
            text+='Оцени выступление по трём критериям. 1 — минимум, 5 — максимум.\n\n'
            for i,category in enumerate(CATEGORIES):
                text+=category+(' — '+s[i]+'/5' if i<len(s) else ' 👈' if i==len(s) else '')+'\n'
            text+='\n'+HINTS[len(s)]+'\nОтветы анонимны. В зачёт идут только полные анкеты.'
            rows=[[button(str(x),rate_key(s,rev,x)) for x in range(1,6)]]
            if editing:
                text+='\nПока не выберешь все три балла, в зачёте останутся прежние оценки.'
                rows.append([button('Оставить прежние оценки',f'show:keep:{current}:{rev}')])
        else:
            rows=[[button('✏️ Изменить оценки',f'show:redo:{current}:{rev}')]]
            text+='✅ Все три оценки приняты!\n'+'\n'.join(f'{c} — {x}/5' for c,x in zip(CATEGORIES,s))
        if edit:api('editMessageText',chat_id=v,message_id=m['message_id'],text=text,reply_markup=kb(rows))
        else:send(v,text,reply_markup=kb(rows))
    def results():
        from fractions import Fraction
        records=db.execute('SELECT * FROM totals WHERE n>0 ORDER BY pos').fetchall()
        if not records:return tell('Полных оценок пока нет.')
        overall=[(Fraction(sum(r[2:]),3*r[1]),people[queue[r[0]-1]]) for r in records]
        best=max(score for score,_ in overall)
        lines=['🏆 Пулитцеровская премия «Жёлтой прессы»']
        for score,name in overall:
            if score==best:
                average=f'{float(score):.2f}'.replace('.',',')
                lines.append(f'👑 {name} — {average} из 5')
        lines.append('Средний балл по трём номинациям')
        for i,category in enumerate(CATEGORIES):
            ranking=sorted(((Fraction(r[i+2],r[1]),people[queue[r[0]-1]],r[1]) for r in records),reverse=True)
            lines.append('\n'+category)
            for value,name,n in ranking:
                word='голос' if n==1 else 'голоса' if n<5 else 'голосов'
                average=f'{float(value):.2f}'.replace('.',',')
                lines.append(('🥇 ' if value==ranking[0][0] else '')+f'{name} — {average} ({n} {word})')
        if len(records)<count:lines.append('Без полных оценок — вне рейтинга.')
        send(uid,'\n'.join(lines))
        return True
    if not cb and command=='/vote':
        if not live:return tell('Сейчас голосование закрыто.')
        if uid==speaker:return tell('Сейчас твоё выступление. За себя не голосуем.')
        ballot(uid)
        return True
    if data.startswith(('show:rate:','show:redo:','show:keep:')):
        if not live or uid==speaker:return tell('Голосование недоступно.')
        s,rev,editing=progress(uid)
        stale='Карточка устарела. Нажми /vote.'
        completed=False
        if data==f'show:redo:{current}:{rev}' and len(s)==3:
            with db:db.execute("INSERT OR REPLACE INTO vote_edit VALUES(?,?,?,'')",(current,uid,rev+1))
        elif data==f'show:keep:{current}:{rev}' and editing:
            with db:db.execute('UPDATE vote_edit SET draft=NULL WHERE pos=? AND voter=?',(current,uid))
        else:
            if len(s)>=3 or data not in [rate_key(s,rev,x) for x in range(1,6)]:
                return tell(stale)
            new=s+data.split(':')[4]
            with db:
                if not editing or len(new)==3:
                    db.execute('INSERT OR REPLACE INTO ratings VALUES(?,?,?)',(current,uid,new))
                    completed=not editing and len(new)==3
                if editing:
                    db.execute('UPDATE vote_edit SET draft=? WHERE pos=? AND voter=?',(None if len(new)==3 else new,current,uid))
        ack('Принято')
        try:
            ballot(uid,True)
        finally:
            if completed:
                try:panel(update=True)
                except (OSError,ValueError,KeyError,http.client.HTTPException):
                    diagnostic('Счётчик доступен через /stage')
        return True
    if uid!=admin:return tell('Управление доступно только ведущей.')
    if not queue:return tell('Открой /stage для создания очереди.')
    if data=='show:results' or (not cb and command=='/results'):
        if current<=count:return tell('Итоги откроются после последнего выступления.')
        if cb:ack('Итоги')
        return results()
    if not cb or data in ('show:refresh','show:build'):
        if cb:ack('Обновлено')
        panel()
        return True
    if data!=f'show:next:{current}:{revision}' or current>count:return tell('Эта кнопка устарела. Открой /stage.')
    if current<count and active!=set(queue):
        verify_existing(db,api)
        if {r[0] for r in db.execute('SELECT uid FROM verified')}!=set(queue):
            return tell('Не все аккаунты подтверждены. Повтори переход позже.')
    with db:
        if live:
            votes=[r[0] for r in db.execute('SELECT scores FROM ratings WHERE pos=? AND length(scores)=3',(current,))]
            sums=[sum(int(s[i]) for s in votes) for i in range(3)]
            db.execute('INSERT INTO totals VALUES(?,?,?,?,?)',(current,len(votes),*sums))
            db.execute('DELETE FROM ratings WHERE pos=?',(current,))
            db.execute('DELETE FROM vote_edit WHERE pos=?',(current,))
            db.execute('DELETE FROM host_panel WHERE pos=?',(current,))
        db.execute('UPDATE stage_state SET current=current+1 WHERE id=1')
    current+=1
    live=current<=count
    if not live:
        ack('Голосование завершено')
        return results()
    speaker=queue[current-1]
    ack('Выступает '+people[speaker])
    failed=0
    for v in queue:
        try:
            if v==speaker:send(v,'🎤 Твоя очередь выступать!')
            else:ballot(v)
        except (OSError,ValueError,KeyError,http.client.HTTPException):
            failed+=1
    panel(f'Не доставлено сообщений — {failed}. Для голосования есть /vote.' if failed else '')
    return True

def dispatch(db,u,api):
    cb=u.get('callback_query',{})
    m=cb.get('message') or u.get('message',{})
    uid=(cb or m).get('from',{}).get('id')
    if not uid or m.get('chat',{}).get('type')!='private' or m['chat'].get('id')!=uid:return
    now=int(time.time())
    def send(to,text,**kw):
        return api('sendMessage',chat_id=to,text=text,protect_content=True,**kw)
    def ack(text):
        try:api('answerCallbackQuery',callback_query_id=cb['id'],text=text)
        except (OSError,ValueError,KeyError, http.client.HTTPException) as ex:
            diagnostic('Подтверждение кнопки недоступно '+type(ex).__name__)
            if text not in ('Твоё задание','Собираю улики!','Ответь на сообщение бота'):
                send(uid,text)
    parts=m.get('text','').split()
    code=parts[1] if not cb and len(parts)==2 and parts[0]=='/start' else ''
    if not identify(db,uid,(cb or m).get('from',{}).get('username'),code):
        reason='Проверь свой @username и открой личную ссылку. Если не получается, напиши организатору.'
        return ack(reason) if cb else send(uid,reason)
    guests=dict(db.execute('SELECT g.name,v.uid FROM guests g LEFT JOIN verified v ON v.uid=g.uid AND v.name=g.name ORDER BY g.rowid'))
    assigned=dict(db.execute("SELECT g.uid,g.target FROM guests g JOIN verified v USING(uid,name) WHERE g.name<>g.target"))
    def valid(asker,subject):
        return subject in guests and assigned.get(asker)==subject and guests[subject]!=asker
    target=assigned.get(uid)
    button=lambda title,data:dict(text=title,callback_data=data)
    if stage(db,api,m,uid,cb,send,ack,button):return
    def menu():
        if not valid(uid,target):return send(uid,'Задание недоступно. Обратись к организатору.')
        for attempt in range(2):
            try:
                result=send(uid,'📸 Собрать улики по твоему делу?\nЗапрос получат остальные подключённые игроки, кроме героя расследования. Ответы придут только тебе.',reply_markup={'inline_keyboard':[[button('📸 Запросить улики','collect')]]})
                diagnostic('Меню доставлено')
                return result
            except urllib.error.HTTPError as ex:
                diagnostic('Меню HTTP '+str(ex.code))
                if ex.code<500:raise
            except (OSError,ValueError,KeyError,http.client.HTTPException) as ex:
                diagnostic('Ошибка меню '+type(ex).__name__)
        diagnostic('Меню не доставлено. Повтори /menu')
    if cb:
        data=cb.get('data','')
        if uid not in guests.values():return ack('Сначала открой личное приглашение.')
        if data in ('menu','collect') or data.startswith('ask:'):
            subject=target if data in ('menu','collect') else data[4:]
            if not valid(uid,subject):return ack('Можно запросить только своё задание. Нажми /menu.')
            if db.execute('SELECT 1 FROM calls WHERE substr(code,1,6)="case2_" AND asker=? AND subject=? AND until>?',(uid,subject,now)).fetchone():
                return ack('Такой запрос уже активен в течение суток.')
            code='case2_'+secrets.token_urlsafe(12)
            with db:db.execute('INSERT INTO calls VALUES(?,?,?,?)',(code,uid,subject,now+86400))
            ack('Собираю улики!')
            msg=(
                f'На слайдах — {subject} 📸\n\n'
                'Поможешь с презентацией? Подойдёт даже одна находка.\n\n'
                '• Фото, где человек один или в компании. Особенно хороши смешные эмоции, неожиданные позы и детали на фоне.\n'
                '• Скрины из общих чатов — смешные фразы, реакции, опросы. Только если в них нет ничего личного.\n'
                '• Скрины лайков под рилсами и мемами, забавных комментариев или репостов. Оставь в кадре сам мем, чтобы шутка была понятна.\n'
                '• История, фирменная фраза или привычка. Хватит пары предложений.\n\n'
                'Где искать? Загляни в общие альбомы или найди сообщения по имени в чате.\n\n'
                'Присылай только то, что можно показать на вечеринке. Личные переписки не присылай. Обрежь уведомления, чужие контакты и всё, что может тебя выдать.\n\n'
                'Нажми «Ответить анонимно» в течение 24 часов. Бот отправит текст и фото только автору запроса без твоего имени.'
            )
            count=0
            for to in guests.values():
                if not to or to in (uid,guests[subject]):continue
                try:
                    note=send(to,msg,reply_markup={'inline_keyboard':[[button('Ответить анонимно','give:'+code)]]})
                except (OSError,ValueError,KeyError,http.client.HTTPException):continue
                with db:db.execute('INSERT OR REPLACE INTO inbox VALUES(?,?,?)',(to,note['message_id'],code))
                count+=1
            if count==0:
                with db:db.execute('DELETE FROM calls WHERE code=?',(code,))
                return send(uid,'Никому не удалось доставить запрос. Попробуй ещё раз.')
            diagnostic('Рассылка завершена. Доставлено '+str(count))
            return send(uid,'Доставлено запросов — '+str(count)+'. Ответы придут сюда.')
        if data.startswith('give:'):
            code=data[5:]
            row=db.execute('SELECT subject,asker FROM calls JOIN inbox USING(code) WHERE uid=? AND msg=? AND code=? AND until>?',(uid,m['message_id'],code,now)).fetchone()
            if code.startswith('case2_') and row and valid(row[1],row[0]) and uid not in (guests[row[0]],row[1]):
                ack('Ответь на сообщение бота')
                note=send(uid,'На слайдах — '+row[0]+'. Ответь на это сообщение текстом или прикрепи фото и скрины как изображения. Можно сразу несколько. Автор запроса увидит и подпись к фото.',reply_markup={'force_reply':True,'input_field_placeholder':'История или фото'})
                with db:db.execute('INSERT OR REPLACE INTO inbox VALUES(?,?,?)',(uid,note['message_id'],code))
                return
        return ack('Запрос больше не активен.')
    text=m.get('text','').strip()
    if text.split(' ')[0]=='/start':
        ans=reply(db,m)
        if not db.execute('SELECT 1 FROM guests WHERE uid=?',(uid,)).fetchone():return send(uid,ans)
        return send(uid,ans,reply_markup={'inline_keyboard':[[button('📸 Запросить улики','collect')]]})
    if uid not in guests.values():return send(uid,'Открой личное приглашение от организатора.')
    if text in ('/menu','/photo','/help'):return menu()
    parent=m.get('reply_to_message',{}).get('message_id')
    if not parent:
        if text:return menu()
        return send(uid,'Ничего не отправлено. Нажми «Ответить» на нужном запросе.')
    link=db.execute('SELECT code FROM inbox WHERE uid=? AND msg=?',(uid,parent)).fetchone()
    row=link and db.execute('SELECT asker,subject FROM calls WHERE code=? AND until>?',(link[0],now)).fetchone()
    if not row or not link[0].startswith('case2_') or not valid(*row) or uid in (row[0],guests[row[1]]):return send(uid,'Не отправлено. Ответь на действующий запрос в течение суток.')
    to,subject=row
    title='💌 Улика • '+subject
    try:
        if m.get('photos'):
            media=[dict(type='photo',media=p['photo'],caption=p['caption']) for p in m['photos']]
            first=media[0]
            combined=(title+'\n'+first['caption']).rstrip()
            if len(combined.encode('utf-16-le'))<=2048:
                first['caption']=combined
            else:
                send(to,title)
            if len(media)==1:
                api('sendPhoto',chat_id=to,photo=first['media'],caption=first['caption'],protect_content=True)
            else:
                api('sendMediaGroup',chat_id=to,media=media,protect_content=True)
        elif m.get('photo'):
            caption=m.get('caption','')
            if len((title+'\n'+caption).encode('utf-16-le'))>2048:
                send(to,title)
                label=caption
            else:label=title+('\n'+caption if caption else '')
            api('sendPhoto',chat_id=to,photo=m['photo'][-1]['file_id'],caption=label,protect_content=True)
        elif text:
            if len((title+'\n'+text).encode('utf-16-le'))>8192:
                send(to,title)
                send(to,text)
            else:send(to,title+'\n'+text)
        else:return send(uid,'Не отправлено. Прикрепи фото как изображение или напиши историю текстом.')
    except urllib.error.HTTPError as ex:
        if ex.code in (400,403):return send(uid,'Не удалось доставить ответ.')
        raise
    if m.get('photos'):
        return send(uid,f"Доставлено фото: {len(media)}. Имя отправителя скрыто.")
    return send(uid,'Улика доставлена без имени отправителя.')

def main():
    key=os.environ.get('TELEGRAM_BOT_TOKEN','').strip()
    db=load_game()
    def api(method,**kw):
        req=urllib.request.Request('https://api.telegram.org/bot'+key+'/'+method,json.dumps(kw).encode(),{'Content-Type':'application/json'})
        timeout=20 if method=='getUpdates' else 3 if method=='answerCallbackQuery' else 8 if method in ('getMe','getWebhookInfo','getChat','sendMessage') else 25
        with urllib.request.urlopen(req,timeout=timeout) as f:return json.load(f)['result']
    while True:
        if not re.fullmatch(r'[0-9]+:[a-zA-Z0-9_-]+',key):
            raise SystemExit("Проверь секрет TELEGRAM_BOT_TOKEN")
        try:
            print('Подключаюсь к Telegram…',flush=True)
            user=api('getMe')['username']
            if api('getWebhookInfo')['url']:
                print('У бота уже настроен webhook. Запуск остановлен.');return
            print('Токен принят. Проверяю аккаунты игроков…',flush=True)
            break
        except urllib.error.HTTPError as ex:
            if ex.code in (401,404):
                print('Telegram не принял токен. Проверь API Token в BotFather.')
                key=''
                continue
            print('Ответ Telegram HTTP',ex.code)
            if ex.code==429:
                time.sleep(30)
                continue
        except (OSError,ValueError,KeyError) as ex:
            reason=getattr(ex,'reason',ex)
            if isinstance(reason,ssl.SSLCertVerificationError):
                print('Ошибка проверки сертификата Telegram. Проверь дату и сеть.');return
            print('Сбой соединения с Telegram.',type(reason).__name__)
        print('Повтор через 5 секунд. Токен повторно вводить не нужно. Остановка Ctrl+C.',flush=True)
        time.sleep(5)
    if user.lower()!=db.execute('SELECT bot_name FROM bot_settings').fetchone()[0].lower():
        raise SystemExit("Это токен другого бота")
    prepare(db)
    verify_existing(db,api)
    rows=db.execute('SELECT name,ticket FROM guests ORDER BY rowid').fetchall()
    links=base/'Приглашения.txt'
    links.write_text('\n\n'.join(n+'\nhttps://t.me/'+user+'?start='+k for n,k in rows),encoding='utf8')
    print('@'+user+' работает • запросы только по своему заданию • /menu. Личные ссылки в файле Приглашения.txt. Не отправляй весь файл. Остановка Ctrl+C.')
    diagnostic('Бот готов')
    off=db.execute('pragma user_version').fetchone()[0]
    while True:
        try:
            with db:cleanup(db)
            pending=db.execute('SELECT 1 FROM album_parts LIMIT 1').fetchone()
            updates=api('getUpdates',offset=off,timeout=1 if pending else 10,allowed_updates=['message','callback_query'])
            for u in updates:
                with db:
                    fresh=db.execute('INSERT OR IGNORE INTO processed VALUES(?,?)',(u['update_id'],int(time.time())+172800)).rowcount
                    if fresh and u.get('message',{}).get('media_group_id'):
                        queue_album(db,u['message'])
                        fresh=False
                if fresh:
                    try:dispatch(db,u,api)
                    except urllib.error.HTTPError as err:
                        diagnostic('Ошибка доставки HTTP '+str(err.code))
                off=int(u['update_id'])+1
                db.execute('pragma user_version='+str(off))
            if len(updates)<100:
                flush_albums(db,api)
        except urllib.error.HTTPError as e:
            diagnostic('Ошибка Telegram HTTP '+str(e.code))
            if e.code in (401,409):return
            time.sleep(10)
        except Exception as ex:
            diagnostic('Сбой обработки '+type(ex).__name__);time.sleep(2)
if __name__=='__main__':
    try:main()
    except KeyboardInterrupt:pass
