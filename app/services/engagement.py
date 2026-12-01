"""Owner-triggered membership diagnostics, reminders and missing payment access repair."""
import html
import time
import uuid
from app.keyboards.inline import button, keyboard
from app.services.telegram import APIError, NetworkError, blocked_recipient
from app.services.monitoring import safe_error
from app.utils.core import member_present, active_access
from app.utils.group_roles import allows
from app.services.payments import money

REMINDER='✨ Tes accès t’attendent !\n\nTu peux retrouver les groupes ci-dessous avec tes accès actuels, sans payer ni refaire les invitations. Choisis un groupe pour le rejoindre.\n\nLa participation reste soumise aux horaires et au locker de chaque groupe.'
REPAIRED='✅ Ton accès payé à « {title} » a été rétabli après vérification par l’administration. Retrouve-le avec le bouton ci-dessous.'

class Engagement:
    def engagement_callback(self,uid,data):
        if data not in ('engagement','engscan','engpayments') and not data.startswith(('engview:','engsend:','engpay:','engfix:','engpaypage:')):return False
        if uid not in self.owners:return True
        if data=='engscan':
            run_id=self.start_engagement(uid);self.show_engagement(uid,run_id)
        elif data.startswith('engsend:'):
            run_id=data.split(':',1)[1];self.request_engagement(uid,run_id);self.show_engagement(uid,run_id)
        elif data.startswith('engview:'):
            parts=data.split(':');self.show_engagement(uid,parts[1],max(0,int(parts[2])) if len(parts)>2 else 0)
        elif data.startswith('engfix:'):
            oid=data.split(':',1)[1];self.repair_missing_payment(uid,oid);self.show_payment_issue(uid,oid)
        elif data.startswith('engpay:'):self.show_payment_issue(uid,data.split(':',1)[1])
        elif data=='engpayments':self.show_payment_issues(uid)
        elif data.startswith('engpaypage:'):self.show_payment_issues(uid,max(0,int(data.split(':')[1])))
        else:self.show_engagement(uid)
        return True

    def start_engagement(self,actor):
        if actor not in self.owners:return None
        with self.db.transaction():
            self.lock_inviter(actor)
            active=self.db.one("SELECT id FROM engagement_runs WHERE actor=? AND status='checking' ORDER BY created DESC LIMIT 1",(actor,))
            if active:return active['id']
            run=uuid.uuid4().hex;now=time.time()
            self.db.run('INSERT INTO engagement_runs(id,actor,created) VALUES (?,?,?)',(run,actor,now))
            self.db.run("""INSERT INTO engagement_targets(run_id,uid,gid,chat,membership)
                SELECT ?,a.uid,a.gid,g.chat,CASE WHEN g.enabled=1 THEN 'pending' ELSE 'unavailable' END
                FROM access a JOIN groups g ON g.id=a.gid JOIN users u ON u.id=a.uid
                WHERE a.revoked=0 AND (a.expires IS NULL OR a.expires>?) AND u.banned=0 AND u.permanent=0
                AND g.role IN ('chat','always','vip')""",(run,now))
            self.db.run('INSERT INTO audit(id,actor,action,created) VALUES (?,?,?,?)',(uuid.uuid4().hex,actor,'engagement:diagnose:'+run,now))
        return run

    def reminder_groups(self,run,uid):
        rows=self.db.all("SELECT * FROM engagement_targets WHERE run_id=? AND uid=? AND membership='absent' ORDER BY gid",(run,uid))
        result=[]
        for row in rows:
            g=self.group(row['gid'])
            if g and g['chat']==row['chat'] and g['enabled'] and g['role'] in ('chat','always','vip') and self.entitled(uid,g):result.append((row,g))
        return result

    def contactable(self,uid,now):
        u=self.user(uid)
        recent=self.db.one('SELECT last_at FROM engagement_cooldowns WHERE uid=?',(uid,))
        return bool(u['menu'] and not u['banned'] and not u['permanent'] and not self.db.setting('dm_blocked:'+str(uid)) and (not recent or now-recent['last_at']>=86400))

    def engagement_candidates(self,run_id,now):
        return self.db.all("""SELECT DISTINCT t.uid FROM engagement_targets t
            JOIN users u ON u.id=t.uid JOIN groups g ON g.id=t.gid
            JOIN access a ON a.uid=t.uid AND a.gid=t.gid
            LEFT JOIN engagement_cooldowns c ON c.uid=t.uid
            LEFT JOIN settings blocked ON blocked.key=('dm_blocked:' || CAST(t.uid AS TEXT))
            WHERE t.run_id=? AND t.membership='absent' AND t.chat=g.chat AND g.enabled=1
            AND g.role IN ('chat','always','vip') AND a.revoked=0 AND (a.expires IS NULL OR a.expires>?)
            AND u.banned=0 AND u.permanent=0 AND u.menu IS NOT NULL AND u.menu!=0
            AND COALESCE(blocked.value,'')='' AND (c.uid IS NULL OR c.last_at<=?) ORDER BY t.uid""",(run_id,now,now-86400))

    def request_engagement(self,actor,run_id):
        if actor not in self.owners:return
        with self.db.transaction():
            suffix='' if self.db.sqlite else ' FOR UPDATE'
            run=self.db.one('SELECT * FROM engagement_runs WHERE id=?'+suffix,(run_id,))
            if not run or run['actor']!=actor or run['status']!='ready' or run['requested']:return
            now=time.time()
            self.db.run('UPDATE engagement_runs SET requested=? WHERE id=?',(now,run_id))
            for row in self.engagement_candidates(run_id,now):
                self.db.run('INSERT INTO engagement_recipients(run_id,uid) VALUES (?,?) ON CONFLICT DO NOTHING',(run_id,row['uid']))
            self.db.run('INSERT INTO audit(id,actor,action,created) VALUES (?,?,?,?)',(uuid.uuid4().hex,actor,'engagement:remind:'+run_id,now))

    def verify_engagement_target(self,row):
        now=time.time();g=self.group(row['gid']);detail='';state='unknown'
        if not g or not g['enabled'] or g['chat']!=row['chat']:state='unavailable'
        elif not self.entitled(row['uid'],g):state='ineligible'
        else:
            try:
                answer=self.api.call('getChatMember',chat_id=g['chat'],user_id=row['uid'])
                if member_present(answer):state='present'
                elif answer.get('status')=='left':state='absent'
                elif answer.get('status')=='kicked':state='kicked'
                else:detail='Statut Telegram non interprétable.'
            except APIError as error:
                if error.code==429:
                    due=now+max(.1,error.retry)
                    self.db.run('UPDATE engagement_targets SET due=? WHERE run_id=? AND uid=? AND gid=?',(due,row['run_id'],row['uid'],row['gid']))
                    self.db.set('engagement:pause',due);return False
                attempts=row['attempts']+1
                if (isinstance(error,NetworkError) or error.code>=500) and attempts<3:
                    self.db.run('UPDATE engagement_targets SET attempts=?,due=? WHERE run_id=? AND uid=? AND gid=?',(attempts,now+min(30,2**attempts),row['run_id'],row['uid'],row['gid']));return False
                state='unknown';detail=safe_error(error)
        self.db.run('UPDATE engagement_targets SET membership=?,checked=?,attempts=0,due=0,detail=? WHERE run_id=? AND uid=? AND gid=?',(state,now,detail,row['run_id'],row['uid'],row['gid']))
        return True

    def engagement_step(self):
        now=time.time()
        if now<float(self.db.setting('engagement:pause','0')):return
        run=self.db.one("SELECT * FROM engagement_runs WHERE status='checking' ORDER BY created LIMIT 1")
        if run:
            row=self.db.one("SELECT * FROM engagement_targets WHERE run_id=? AND membership='pending' AND due<=? ORDER BY uid,gid LIMIT 1",(run['id'],now))
            if row:self.verify_engagement_target(row)
            if not self.db.one("SELECT 1 FROM engagement_targets WHERE run_id=? AND membership='pending' LIMIT 1",(run['id'],)):
                self.db.run("UPDATE engagement_runs SET status='ready' WHERE id=?",(run['id'],))
            return
        recipient=self.db.one("SELECT r.*,d.requested FROM engagement_recipients r JOIN engagement_runs d ON d.id=r.run_id WHERE r.state='ready' AND r.due<=? ORDER BY d.requested,r.uid LIMIT 1",(now,))
        if not recipient:return
        run_id=recipient['run_id'];uid=recipient['uid']
        if not self.contactable(uid,now):return self.finish_reminder(run_id,uid,'skipped')
        # Refresh actual membership after the admin's click, one network lookup per step.
        rows=self.reminder_groups(run_id,uid)
        for target,g in rows:
            if target['checked']<recipient['requested']:
                if target['due']>now:
                    self.db.run('UPDATE engagement_recipients SET due=? WHERE run_id=? AND uid=?',(target['due'],run_id,uid));return
                self.verify_engagement_target(target);return
        if not rows:return self.finish_reminder(run_id,uid,'skipped')
        if now<float(self.db.setting('engagement:next_send','0')):return
        buttons=[[button(g['title'][:60],url=self.deep('g_'+g['id']))] for _,g in rows[:20]]
        if len(rows)>20:buttons.append([button(self.tr(uid,'🚪 Retrouver mon accès'),url=self.deep())])
        # Claim before sending: on restart a claimed send is classified as uncertain.
        with self.db.transaction():
            self.db.run("UPDATE engagement_recipients SET state='sending' WHERE run_id=? AND uid=?",(run_id,uid))
            previous=self.db.one('SELECT last_at FROM engagement_cooldowns WHERE uid=?',(uid,))
            self.db.run('INSERT INTO engagement_cooldowns(uid,last_at) VALUES (?,?) ON CONFLICT(uid) DO UPDATE SET last_at=excluded.last_at',(uid,now))
        self.db.set('engagement:next_send',now+1)
        try:self.api.call('sendMessage',chat_id=uid,text=self.tr(uid,REMINDER),reply_markup=keyboard(*buttons))
        except APIError as error:
            if error.code==429:
                with self.db.transaction():
                    if previous:self.db.run('UPDATE engagement_cooldowns SET last_at=? WHERE uid=?',(previous['last_at'],uid))
                    else:self.db.run('DELETE FROM engagement_cooldowns WHERE uid=?',(uid,))
                    self.db.run("UPDATE engagement_recipients SET state='ready',due=? WHERE run_id=? AND uid=?",(now+max(.1,error.retry),run_id,uid))
                self.db.set('engagement:pause',now+max(.1,error.retry));return
            if blocked_recipient(error):
                self.db.set('dm_blocked:'+str(uid),now);state='unreachable'
            elif isinstance(error,NetworkError) or error.code>=500:state='uncertain'
            else:state='failed'
            if state!='unreachable':self.record_failure('engagement:send',error)
            return self.finish_reminder(run_id,uid,state)
        except Exception as error:
            self.record_failure('engagement:send',error)
            return self.finish_reminder(run_id,uid,'uncertain')
        self.finish_reminder(run_id,uid,'sent')

    def finish_reminder(self,run,uid,state):
        self.db.run('UPDATE engagement_recipients SET state=? WHERE run_id=? AND uid=?',(state,run,uid))

    def show_engagement(self,uid,run_id=None,page=0):
        if uid not in self.owners:return
        run=self.db.one('SELECT * FROM engagement_runs WHERE id=? AND actor=?',(run_id,uid)) if run_id else self.db.one('SELECT * FROM engagement_runs WHERE actor=? ORDER BY created DESC LIMIT 1',(uid,))
        rows=[];lines=['<b>🔎 Accès dormants / VIP</b>', 'Un accès est un droit pour un groupe : une personne peut en avoir plusieurs.', 'Le diagnostic consulte Telegram. Il ne prouve pas qu’un message privé a été lu.', 'Aucune relance n’est envoyée par le simple diagnostic.']
        if run:
            targets=self.db.all('SELECT * FROM engagement_targets WHERE run_id=?',(run['id'],))
            labels={'pending':'à vérifier','present':'présents confirmés','absent':'absents confirmés','kicked':'bannis dans Telegram, à examiner','unknown':'présence inconnue','unavailable':'groupe indisponible','ineligible':'accès devenu invalide'}
            lines+=['\nDiagnostic du '+self.time_label(run['created']),f'{len(targets)} accès · {len({t["uid"] for t in targets})} personnes distinctes']
            for state,label in labels.items():
                n=sum(t['membership']==state for t in targets)
                if n:lines.append(f'• {n} {label}')
            for failure in [t for t in targets if t['detail']][:2]:
                lines.append('⚠️ Vérification '+str(failure['uid'])+' : '+html.escape(failure['detail'][:140]))
            eligible=self.engagement_candidates(run['id'],time.time())
            lines.append(f'Personnes relançables maintenant : {len(eligible)}')
            lines.append('Un seul message par personne, avec ses groupes. Maximum une relance par 24 h. Les accès expirés/révoqués, comptes bannis et conversations non joignables sont exclus.')
            if run['status']=='checking':lines.append('\n⏳ Vérification en arrière-plan. Actualise pour suivre la progression.')
            elif not run['requested']:
                if eligible:rows.append([button(f'📣 Relancer les {len(eligible)} personnes', 'engsend:'+run['id'])])
            else:
                states=self.db.all('SELECT state,COUNT(*) AS n FROM engagement_recipients WHERE run_id=? GROUP BY state',(run['id'],))
                translations={'ready':'en attente','sending':'en cours','sent':'envoyées','skipped':'ignorées après vérification','unreachable':'non joignables','uncertain':'livraison non confirmée','failed':'en échec'}
                lines.append('\nRelances : '+(', '.join(str(r['n'])+' '+translations.get(r['state'],r['state']) for r in states) or 'aucun destinataire'))
            groups=self.db.all('SELECT DISTINCT g.id,g.title FROM groups g JOIN engagement_targets t ON t.gid=g.id WHERE t.run_id=? ORDER BY g.title,g.id',(run['id'],))
            pages=max(1,(len(groups)+2)//3);page=min(page,pages-1)
            for g in groups[page*3:page*3+3]:
                values=[t for t in targets if t['gid']==g['id']]
                present=sum(t['membership']=='present' for t in values);absent=sum(t['membership']=='absent' for t in values)
                lines.append('\n<b>'+html.escape(g['title'][:80])+f'</b> · {len(values)} accès\n{present} présents · {absent} absents · {len(values)-present-absent} autres / à vérifier')
            if pages>1:rows.append([button('◀️',f'engview:{run["id"]}:{max(0,page-1)}'),button(f'{page+1}/{pages} ▶️',f'engview:{run["id"]}:{min(pages-1,page+1)}')])
            rows.append([button('🔄 Actualiser',f'engview:{run["id"]}:{page}')])
        rows.extend([[button('🔎 Lancer un diagnostic','engscan')],[button('💳 Vérifier les accès payés','engpayments')],[button('⬅️ Statistiques','stats:7')]])
        self.screen(uid,'\n'.join(lines),rows)

    def payment_access_issue(self,o):
        g=self.group(o['gid']);u=self.user(o['uid']);a=self.access(o['uid'],o['gid']);now=time.time()
        if o['status']!='approved':return 'unconfirmed','Paiement non validé : vérifier sa réception.'
        newer=self.db.one("SELECT id FROM manual_orders WHERE uid=? AND gid=? AND status='approved' AND (COALESCE(reviewed_at,0)>? OR (COALESCE(reviewed_at,0)=? AND id>?)) LIMIT 1",(o['uid'],o['gid'],o['reviewed_at'] or 0,o['reviewed_at'] or 0,o['id']))
        if newer:return 'superseded','Un paiement plus récent existe : examiner celui-ci.'
        if not o['reviewed_at']:return 'unknown','Date de validation inconnue : vérification manuelle.'
        if u['banned'] or u['permanent']:return 'security','Compte banni : ne pas rétablir automatiquement.'
        if not g or not g['enabled'] or not allows(g['role'],'prices'):return 'group','Groupe indisponible ou rôle modifié.'
        if o['monthly'] and o['reviewed_at']+30*86400<=now:return 'expired','Période payée terminée : ce n’est pas un accès manquant.'
        if not a:return 'missing','Paiement validé mais aucun accès enregistré : réparation possible.'
        if a['revoked']:return 'revoked','Accès révoqué : vérifier la sanction avant toute décision.'
        if not active_access(a,now):return 'inconsistent','Accès expiré alors que la période payée paraît encore valable : vérifier manuellement.'
        return 'active','Accès actif. Le diagnostic de présence permet de vérifier si ce membre a rejoint le groupe.'

    def show_payment_issues(self,uid,page=0):
        if uid not in self.owners:return
        orders=self.db.all("SELECT o.* FROM manual_orders o WHERE o.status='approved' AND NOT EXISTS (SELECT 1 FROM manual_orders newer WHERE newer.status='approved' AND newer.uid=o.uid AND newer.gid=o.gid AND (COALESCE(newer.reviewed_at,0)>COALESCE(o.reviewed_at,0) OR (COALESCE(newer.reviewed_at,0)=COALESCE(o.reviewed_at,0) AND newer.id>o.id))) ORDER BY o.reviewed_at DESC")
        issues=[];active=expired=0
        for o in orders:
            code,label=self.payment_access_issue(o)
            if code=='active':active+=1
            elif code=='expired':expired+=1
            else:issues.append((o,label))
        pending=self.db.one("SELECT COUNT(*) AS n FROM manual_orders WHERE status='review'")['n']
        conflicts=self.db.one("SELECT COUNT(*) AS n FROM manual_orders WHERE status='conflict'")['n']
        pages=max(1,(len(issues)+4)//5);page=min(page,pages-1)
        text=f'<b>💳 Accès payés</b>\nDernier paiement validé par personne et groupe :\n{active} accès actifs · {expired} périodes terminées\n{len(issues)} cas à examiner\n\nPaiements à vérifier : {pending} · conflits : {conflicts}\nUne capture ou un paiement en attente ne constitue pas un paiement validé.'
        rows=[]
        for o,label in issues[page*5:page*5+5]:
            g=self.group(o['gid']);title=g['title'] if g else o['gid']
            text+='\n\n'+html.escape(title)+f' · utilisateur {o["uid"]}\n'+html.escape(label)
            rows.append([button('Examiner '+str(o['uid'])+' · '+title[:28],'engpay:'+o['id'])])
        if pages>1:rows.append([button('◀️','engpaypage:'+str(max(0,page-1))),button(f'{page+1}/{pages} ▶️','engpaypage:'+str(min(pages-1,page+1)))])
        rows.extend([[button('📋 Paiements à vérifier','payments')],[button('⬅️ Diagnostic','engagement')]])
        self.screen(uid,text,rows)

    def show_payment_issue(self,uid,oid):
        if uid not in self.owners:return
        o=self.db.one('SELECT * FROM manual_orders WHERE id=?',(oid,))
        if not o:return self.show_payment_issues(uid)
        code,label=self.payment_access_issue(o);g=self.group(o['gid']);rows=[]
        text='<b>💳 Vérification de l’accès payé</b>\n'+html.escape(g['title'] if g else o['gid'])+f'\nUtilisateur : {o["uid"]}\n'+money(o['total'],o['currency'])+'\n'+html.escape(label)
        if code=='missing':
            text+='\n\nLa réparation conserve la date de fin d’origine. Elle ne débannit pas un compte sanctionné. Un message personnel sera envoyé.'
            if o['monthly']:text+='\nFin de la période : '+self.time_label(o['reviewed_at']+30*86400)
            rows.append([button('🛠 Rétablir cet accès et prévenir','engfix:'+oid)])
        rows.extend([[button('Voir le paiement','review:'+oid)],[button('⬅️ Accès payés','engpayments')]])
        self.screen(uid,text,rows)

    def repair_missing_payment(self,actor,oid):
        if actor not in self.owners:return False
        preview=self.db.one('SELECT * FROM manual_orders WHERE id=?',(oid,))
        if not preview or self.payment_access_issue(preview)[0]!='missing':return False
        target=self.group(preview['gid'])
        member=self.api.call('getChatMember',chat_id=target['chat'],user_id=preview['uid'])
        if member.get('status')=='kicked':raise ValueError('Membre banni dans Telegram : vérifier la sanction avant de rétablir cet accès.')
        if not member_present(member) and member.get('status')!='left':raise ValueError('Présence Telegram non confirmée : réessayer la vérification avant réparation.')
        with self.db.transaction():
            suffix='' if self.db.sqlite else ' FOR UPDATE'
            o=self.db.one('SELECT * FROM manual_orders WHERE id=?'+suffix,(oid,))
            if not o:return False
            self.lock_inviter(o['uid'])
            if self.payment_access_issue(o)[0]!='missing':return False
            g=self.group(o['gid']);expires=o['reviewed_at']+30*86400 if o['monthly'] else None
            self.grant(o['uid'],g,'payment',expires)
            self.enqueue('sendMessage',dict(chat_id=o['uid'],text=self.tr(o['uid'],REPAIRED).format(title=g['title']),reply_markup=keyboard([button(self.tr(o['uid'],'🚪 Retrouver mon accès'),url=self.deep('g_'+g['id']))]),_payment_repair=oid))
            self.db.run('INSERT INTO audit(id,actor,action,created) VALUES (?,?,?,?)',(uuid.uuid4().hex,actor,'payment_access_repair:'+oid,time.time()))
        return True
