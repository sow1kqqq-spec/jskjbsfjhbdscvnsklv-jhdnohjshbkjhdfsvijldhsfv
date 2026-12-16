from dataclasses import dataclass
import json
from pathlib import Path

@dataclass(frozen=True)
class Config:
    bot_token: str
    owner_id: int
    admin_ids: frozenset
    allowed_user_ids: frozenset
    public_access: bool

    def can_use(self, user_id):
        return (self.public_access or user_id==self.owner_id
                or user_id in self.admin_ids or user_id in self.allowed_user_ids)

def read_config(path):
    if not path.is_file():
        raise ValueError(f"Create {path.name} from config.example.json.")
    try:
        data=json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError,ValueError) as error:
        raise ValueError("config.json must be valid JSON.") from error
    if not isinstance(data,dict):
        raise ValueError("config.json must contain a JSON object.")

    def number(field,value):
        if type(value) is not int or value<=0:
            raise ValueError(f"{field} must contain a positive numeric Telegram ID.")
        return value

    def ids(field):
        values=data.get(field,[])
        if not isinstance(values,list):
            raise ValueError(f"{field} must be a JSON list.")
        return frozenset(number(field,value) for value in values)

    token=data.get("bot_token","")
    public=data.get("public_access",False)
    if not isinstance(token,str) or not isinstance(public,bool):
        raise ValueError("Check bot_token and public_access in config.json.")
    return Config(token.strip(),number("owner_id",data.get("owner_id")),ids("admin_ids"),
                  ids("allowed_user_ids"),public)
