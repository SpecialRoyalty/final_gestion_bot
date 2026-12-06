from app.keyboards.inline import button

class Trials:
    def proof_minutes(self,g):
        return max(1,min(1440,int(self.db.setting('proof_minutes:'+g['id'],'10'))))

    def proof_eligible(self,uid,g):
        return self.db.setting('proof_invite:'+g['id'],'0')!='1' or bool(self.db.one('SELECT 1 FROM referrals WHERE inviter=? AND valid=1',(uid,)))

    def trial_callback(self,uid,data):
        if data.startswith(('proofreadmit:','confirmproof:')):
            parts=data.split(':');g=self.group(parts[1]) if len(parts)>1 else None
            if not g or g['role']!='proof' or not self.admin(uid,g,fresh=True):return True
            if parts[0]=='proofreadmit':
                self.db.run('UPDATE users SET pending=? WHERE id=?',(data,uid))
                self.screen(uid,'Envoie l’identifiant numérique du membre exclu à tort lors de sa première entrée. Une visite déjà consommée ou un bannissement du réseau ne sera pas réinitialisé.',[[button('⬅️ Annuler','a:'+g['id'])]])
            elif len(parts)==3:
                self.readmit_first_proof(uid,g,int(parts[2]))
                self.screen(uid,'✅ Ce membre peut réessayer sa première visite. Il doit ouvrir la page du groupe dans le bot puis appuyer sur Entrer.',[[button('⬅️ Groupe','a:'+g['id'])]])
            return True
        if not data.startswith('trial:'):return False
        parts=data.split(':');g=self.group(parts[1]) if len(parts)>1 else None
        if not g or g['role']!='proof' or not self.admin(uid,g,fresh=True):return True
        if len(parts)==3:
            if parts[2]=='invite':self.db.set('proof_invite:'+g['id'],'0' if self.db.setting('proof_invite:'+g['id'],'0')=='1' else '1')
            elif parts[2] in ('5','10','15','30','60','120','240','1440'):self.db.set('proof_minutes:'+g['id'],parts[2])
        rows=[[button(str(n)+' min','trial:'+g['id']+':'+str(n)) for n in values] for values in ((5,10,15),(30,60,120),(240,1440))]
        state='ON' if self.db.setting('proof_invite:'+g['id'],'0')=='1' else 'OFF'
        rows += [[button('Invitation préalable : '+state,'trial:'+g['id']+':invite')],[button('⬅️ Retour','a:'+g['id'])]]
        self.screen(uid,'<b>👀 Visite découverte</b>\nDurée : '+str(self.proof_minutes(g))+' minutes à partir de l’entrée.\nUne visite par personne.\n\nInvitation préalable ON : au moins une personne réellement invitée avec une invitation validée dans le réseau. Partager un lien seul ne suffit pas.',rows)
        return True

    def prepare_proof_entry(self,uid,g):
        """Reserve eligibility only. No entitlement or used-visit marker before admission."""
        import time
        with self.db.transaction():
            self.lock_inviter(uid)
            if self.user(uid)['banned'] or self.user(uid)['permanent'] or not g['enabled'] or not self.proof_eligible(uid,g):return None
            if self.db.one('SELECT 1 FROM proof_used WHERE uid=? AND gid=?',(uid,g['id'])):return None
            self.db.run("INSERT INTO proof_admissions(uid,gid,chat,created,duration) VALUES (?,?,?,?,?) ON CONFLICT(uid,gid) DO UPDATE SET chat=excluded.chat,state='pending',created=excluded.created,duration=excluded.duration WHERE proof_admissions.state='failed' OR proof_admissions.chat!=excluded.chat",(uid,g['id'],g['chat'],time.time(),self.proof_minutes(g)*60))
            return self.db.one('SELECT * FROM proof_admissions WHERE uid=? AND gid=?',(uid,g['id']))

    def confirm_proof_entry(self,uid,g,stamp=None,direct=False):
        import time
        # A real chat_member arrival can precede the approval response, or be approved by an admin.
        if direct and not self.entitled(uid,g):self.prepare_proof_entry(uid,g)
        with self.db.transaction():
            self.lock_inviter(uid)
            u=self.user(uid)
            if u['banned'] or u['permanent'] or not g['enabled']:return False
            if self.entitled(uid,g):return True
            pending=self.db.one('SELECT * FROM proof_admissions WHERE uid=? AND gid=?',(uid,g['id']))
            if not pending or pending['state']!='pending' or pending['chat']!=g['chat'] or not self.proof_eligible(uid,g):return False
            used=self.db.run('INSERT INTO proof_used(uid,gid) VALUES (?,?) ON CONFLICT DO NOTHING',(uid,g['id'])).rowcount
            if not used:return False
            now=time.time();started=max(pending['created'],min(now,stamp if stamp is not None else now))
            self.grant(uid,g,'proof',started+pending['duration'])
            self.db.run("UPDATE proof_admissions SET state='active' WHERE uid=? AND gid=?",(uid,g['id']))
            self.db.set('proof:last:'+g['id'],'Entrée confirmée pour '+str(uid)+' · '+self.time_label(now))
            return True

    def proof_join_request(self,q,g,own_link):
        import time
        from app.services.telegram import APIError,NetworkError
        from app.utils.core import member_present
        from app.services.monitoring import safe_error
        uid=q['from']['id'];u=self.user(uid);reason=''
        if not g['enabled']:reason='Groupe désactivé.'
        elif u['banned'] or u['permanent']:reason='Compte interdit dans le réseau.'
        elif not own_link:reason='Lien personnel absent, expiré ou destiné à un autre groupe. Ouvrir une nouvelle visite dans le bot.'
        elif self.entitled(uid,g):
            return self.api.call('approveChatJoinRequest',chat_id=g['chat'],user_id=uid)
        elif not self.proof_eligible(uid,g):reason='Invitation préalable activée : aucune invitation validée pour ce membre.'
        elif self.db.one('SELECT 1 FROM proof_used WHERE uid=? AND gid=?',(uid,g['id'])):reason='Visite déjà consommée ; contrôler l’historique avant de la réinitialiser.'
        if reason:
            self.db.set('proof:last:'+g['id'],str(uid)+' · '+reason)
            return self.api.call('declineChatJoinRequest',chat_id=g['chat'],user_id=uid)
        prior=self.db.one('SELECT * FROM proof_admissions WHERE uid=? AND gid=?',(uid,g['id']))
        pending=self.prepare_proof_entry(uid,g)
        if not pending:
            if self.entitled(uid,g):return self.api.call('approveChatJoinRequest',chat_id=g['chat'],user_id=uid)
            return self.api.call('declineChatJoinRequest',chat_id=g['chat'],user_id=uid)
        if prior and prior['state']=='pending' and prior['chat']==g['chat']:
            member=self.api.call('getChatMember',chat_id=g['chat'],user_id=uid)
            if member_present(member):return self.confirm_proof_entry(uid,g)
        try:
            self.api.call('approveChatJoinRequest',chat_id=g['chat'],user_id=uid)
        except APIError as error:
            self.db.set('proof:last:'+g['id'],str(uid)+' · Approbation non confirmée : '+safe_error(error))
            if error.code==400 and any(t in str(error).lower() for t in ('user_already_participant','hide_requester_missing','requester_missing')):
                member=self.api.call('getChatMember',chat_id=g['chat'],user_id=uid)
                if member_present(member):return self.confirm_proof_entry(uid,g)
            if error.code in (400,403):
                self.db.run("UPDATE proof_admissions SET state='failed' WHERE uid=? AND gid=? AND state='pending'",(uid,g['id']))
            raise
        return self.confirm_proof_entry(uid,g)

    def trial_input(self,actor,m,pending):
        if not pending.startswith('proofreadmit:'):return False
        g=self.group(pending.split(':',1)[1])
        if not g or g['role']!='proof' or not self.admin(actor,g,fresh=True):return True
        value=m.get('text','').strip()
        if not value.isdigit() or int(value)<=0:raise ValueError('Envoie un identifiant utilisateur numérique positif.')
        uid=int(value);self.check_first_proof(uid,g)
        self.db.run('UPDATE users SET pending=NULL WHERE id=?',(actor,))
        self.screen(actor,'Confirmer la réadmission de '+str(uid)+' pour sa première visite ? Vérifie que cette exclusion était bien due au problème d’entrée.',[[button('✅ Confirmer la réadmission',f'confirmproof:{g["id"]}:{uid}')],[button('⬅️ Annuler','a:'+g['id'])]])
        return True

    def check_first_proof(self,uid,g):
        u=self.user(uid)
        if not g['enabled']:raise ValueError('Active d’abord le groupe.')
        if u['banned'] or u['permanent'] or self.db.setting('link_ban:'+str(uid)):raise ValueError('Bannissement de sécurité : aucune réadmission automatique.')
        if self.db.one('SELECT 1 FROM proof_used WHERE uid=? AND gid=?',(uid,g['id'])):raise ValueError('Visite déjà enregistrée comme utilisée : vérifier son historique avant toute décision.')
        if not self.proof_eligible(uid,g):raise ValueError('Ce membre doit encore remplir la condition d’invitation préalable.')

    def readmit_first_proof(self,actor,g,uid):
        import json,time,uuid
        if g['role']!='proof' or not self.admin(actor,g,fresh=True):return False
        with self.db.transaction():
            self.lock_inviter(uid);self.check_first_proof(uid,g)
            self.api.call('unbanChatMember',chat_id=g['chat'],user_id=uid,only_if_banned=True)
            for job in self.db.all("SELECT id,payload FROM jobs WHERE method='banChatMember'"):
                payload=json.loads(job['payload'])
                if payload.get('user_id')==uid and payload.get('chat_id')==g['chat'] and payload.get('_admission')==g['id']:
                    self.db.run('DELETE FROM jobs WHERE id=?',(job['id'],))
            self.db.run('INSERT INTO audit(id,actor,action,created) VALUES (?,?,?,?)',(uuid.uuid4().hex,actor,'proof_readmit:'+g['id']+':'+str(uid),time.time()))
        return True
