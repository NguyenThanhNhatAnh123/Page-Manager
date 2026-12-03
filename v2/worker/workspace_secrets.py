"""Workspace-bound credential encryption."""
import base64
import hmac
import os

from cryptography.fernet import Fernet


class SecretBox:
    def __init__(self,owner,master_key=None):
        master=base64.urlsafe_b64decode(master_key if master_key is not None else os.environ['PM_ENCRYPTION_KEY'])
        self.box=Fernet(base64.urlsafe_b64encode(hmac.digest(master,owner.encode(),'sha256')))
    def encrypt(self,value):return 'pmv2:'+self.box.encrypt(value.encode()).decode()
    def decrypt(self,value):
        if not isinstance(value,str) or not value.startswith('pmv2:'):raise ValueError('Token cần được chuyển đổi trên máy cũ.')
        return self.box.decrypt(value[5:].encode()).decode()
