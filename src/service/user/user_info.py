import os, sys
import threading
import time
import json
from pathlib import Path

root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

from src.api.auth.login import login, login_passport, inference_passport_for_bind
from src.service.bank.bank_account_service import getMaxhqbBank
from src.common.logger import get_logger
from src.common.constant import DEFAULT_USER
from src.service.user.user_token_store import UserTokenStore

_cache_lock = threading.Lock()
_user_cache = {}
_CACHE_TTL_SEC = 1800
_FILE_CACHE_TTL_SEC = 8640000000
_FILE_CACHE_PATH = Path(__file__).resolve().parent / 'user_cache.json'
logger = get_logger(__name__)

def _get_cached_user(account: str, password: str):
    key = (account, password)
    with _cache_lock:
        entry = _user_cache.get(key)
        if not entry:
            return None
        if time.time() - entry[1] > _CACHE_TTL_SEC:
            _user_cache.pop(key, None)
            return None
        return entry[0]

def _set_user_cache(user):
    key = (getattr(user, "account", None), getattr(user, "password", None))
    if not all(key):
        return
    with _cache_lock:
        _user_cache[key] = (user, time.time())

def _ensure_bank(user):
    if user is None:
        return user
    if getattr(user, '_ensuring_bank', False):
        return user
    try:
        has_bank = getattr(user, 'max_hqb_bank', None) is not None
        if not has_bank:
            setattr(user, '_ensuring_bank', True)
            user2 = getMaxhqbBank(user)
            return user2 or user
        return user
    except Exception:
        return user
    finally:
        try:
            setattr(user, '_ensuring_bank', False)
        except Exception:
            pass

def _user_to_dict(user):
    return {
        'account': getattr(user, 'account', None),
        'mobile_phone': getattr(user, 'mobile_phone', None) or getattr(user, 'account', None),
        'password': getattr(user, 'password', None),
        'c_token': getattr(user, 'c_token', None),
        'u_token': getattr(user, 'u_token', None),
        'customer_no': getattr(user, 'customer_no', None),
        'customer_name': getattr(user, 'customer_name', None),
        'index': getattr(user, 'index', None),
        'passport_id': getattr(user, 'passport_id', None),
        'passport_uid': getattr(user, 'passport_uid', None),
        'passport_ctoken': getattr(user, 'passport_ctoken', None),
        'passport_utoken': getattr(user, 'passport_utoken', None),
        'ts': int(time.time()),
    }

def _save_file_cache(user):
    try:
        account = getattr(user, 'account', None)
        if not account:
            return
        
        data = _user_to_dict(user)
        
        # 读取现有缓存
        existing_data = {}
        if _FILE_CACHE_PATH.exists():
            try:
                existing_data = json.loads(_FILE_CACHE_PATH.read_text(encoding='utf-8'))
            except Exception:
                pass
        
        # 迁移旧格式：如果顶层有 account 字段且没有 users 字段，转为新格式
        if 'account' in existing_data and 'users' not in existing_data:
            old_acc = existing_data.get('account')
            if old_acc:
                existing_data = {
                    "users": {old_acc: existing_data},
                    "last_active_account": old_acc
                }
        
        # 确保基本结构存在
        if "users" not in existing_data:
            existing_data["users"] = {}
        
        # 更新当前用户
        existing_data["users"][account] = data
        existing_data["last_active_account"] = account
        
        _FILE_CACHE_PATH.write_text(json.dumps(existing_data, ensure_ascii=False), encoding='utf-8')
    except Exception as e:
        logger.error(f"保存文件缓存失败: {e}")

def _load_file_cache(account: str, password: str):
    try:
        if not _FILE_CACHE_PATH.exists():
            return None
        raw = json.loads(_FILE_CACHE_PATH.read_text(encoding='utf-8'))
        
        # 处理新格式
        if "users" in raw:
            user_data = raw["users"].get(account)
            if not user_data:
                return None
            # 简单校验密码
            if user_data.get('password') != password:
                return None
            from src.domain.user.User import User
            return User.from_dict(user_data)
        
        # 处理旧格式
        if raw.get('account') != account or raw.get('password') != password:
            return None
        from src.domain.user.User import User
        user = User.from_dict(raw)
        return user
    except Exception:
        return None

def invalidate_user_cache(account: str, password: str):
    key = (account, password)
    with _cache_lock:
        _user_cache.pop(key, None)

def update_user_cache(user):
    """
    主动更新用户缓存（内存+文件+数据库），通常在重新登录获取新token后调用
    """
    if not user:
        return
    _set_user_cache(user)
    _save_file_cache(user)
    try:
        UserTokenStore().upsert(user)
    except Exception as e:
        logger.warning(f"写入用户令牌数据库失败: {e}", extra={"account": getattr(user, "account", None)})

def get_user_all_info(account: str, password: str, ensure_bank: bool = True):
    cached = _get_cached_user(account, password)
    if cached is not None:
        if ensure_bank:
            cached = _ensure_bank(cached)
        _set_user_cache(cached)
        logger.info("令牌来源: 内存缓存", extra={"account": account, "token_source": "cache"})
        return cached
    file_cached = _load_file_cache(account, password)
    if file_cached is not None:
        if ensure_bank:
            file_cached = _ensure_bank(file_cached)
        _set_user_cache(file_cached)
        logger.info("令牌来源: 文件缓存", extra={"account": account, "token_source": "file_cache"})
        return file_cached
    # 若未提供有效密码且为默认账号，使用默认用户密码
    if not password and getattr(DEFAULT_USER, 'account', None) == account:
        password = getattr(DEFAULT_USER, 'password', '')
    store = UserTokenStore()
    db_user = store.get(account)
    if db_user is not None:
        # 填充密码（避免下游交易接口因密码为空抛错）
        try:
            setattr(db_user, 'password', password)
            if not getattr(db_user, 'paypassword', None):
                setattr(db_user, 'paypassword', password)
        except Exception:
            pass
        if ensure_bank:
            db_user = _ensure_bank(db_user)
        _set_user_cache(db_user)
        _save_file_cache(db_user)
        logger.info("令牌来源: 数据库", extra={"account": account, "token_source": "database"})
        return db_user
    user = login(account, password)
    if not user:
        logger.error("登录失败", extra={"account": account})
        raise UserLoginError(account, "登录接口返回失败")
    
    user = inference_passport_for_bind(user)
    if not user:
        logger.error("passport推断失败", extra={"account": account})
        raise UserLoginError(account, "passport推断失败")
    if ensure_bank:
        user = getMaxhqbBank(user)
    if user:
        update_user_cache(user)
        logger.info("令牌来源: 登录聚合", extra={"account": account, "token_source": "login"})
    return user

def refresh_user_tokens(account: str, password: str, ensure_bank: bool = True):
    user = _get_cached_user(account, password)
    if not user:
        user = _load_file_cache(account, password)
    if not user:
        user = login(account, password)
        if not user:
            raise UserLoginError(account, "强制重新登录失败")
        user = inference_passport_for_bind(user) or login_passport(user)
        if not user:
            raise UserLoginError(account, "强制重新登录后passport获取失败")
        if ensure_bank:
            user = _ensure_bank(user)
        update_user_cache(user)
        logger.info("令牌来源: 强制重新登录", extra={"account": account, "token_source": "force_login"})
        return user
    u1 = inference_passport_for_bind(user) or login_passport(user)
    if not u1:
        invalidate_user_cache(account, password)
        fresh_user = login(account, password)
        if not fresh_user:
            raise UserLoginError(account, "刷新失败后重新登录失败")
        fresh_user = inference_passport_for_bind(fresh_user) or login_passport(fresh_user)
        if not fresh_user:
            raise UserLoginError(account, "刷新失败后重新登录passport获取失败")
        if ensure_bank:
            fresh_user = _ensure_bank(fresh_user)
        update_user_cache(fresh_user)
        logger.info("令牌来源: 刷新失败后重新登录", extra={"account": account, "token_source": "refresh_login"})
        return fresh_user
    u2 = inference_passport_for_bind(u1)
    if not u2:
        invalidate_user_cache(account, password)
        fresh_user = login(account, password)
        if not fresh_user:
            raise UserLoginError(account, "二次刷新失败后重新登录失败")
        fresh_user = inference_passport_for_bind(fresh_user) or login_passport(fresh_user)
        if not fresh_user:
            raise UserLoginError(account, "二次刷新失败后重新登录passport获取失败")
        if ensure_bank:
            fresh_user = _ensure_bank(fresh_user)
        update_user_cache(fresh_user)
        logger.info("令牌来源: 二次刷新失败后重新登录", extra={"account": account, "token_source": "refresh_login_retry"})
        return fresh_user
    if ensure_bank:
        u2 = _ensure_bank(u2)
    update_user_cache(u2)
    logger.info("令牌来源: 刷新凭证", extra={"account": account, "token_source": "refresh"})
    return u2

def get_user_from_store_or_cache(account: str, password: str, ensure_bank: bool = True):
    cached = _get_cached_user(account, password)
    if cached is not None:
        if ensure_bank:
            cached = _ensure_bank(cached)
        _set_user_cache(cached)
        logger.info("令牌来源: 内存缓存(无登录)", extra={"account": account, "token_source": "cache_nologin"})
        return cached
    file_cached = _load_file_cache(account, password)
    if file_cached is not None:
        if ensure_bank:
            file_cached = _ensure_bank(file_cached)
        _set_user_cache(file_cached)
        logger.info("令牌来源: 文件缓存(无登录)", extra={"account": account, "token_source": "file_cache_nologin"})
        return file_cached
    try:
        # 若未提供有效密码且为默认账号，使用默认用户密码
        if not password and getattr(DEFAULT_USER, 'account', None) == account:
            password = getattr(DEFAULT_USER, 'password', '')
        store = UserTokenStore()
        db_user = store.get(account)
        if db_user is not None:
            # 填充密码（避免下游交易接口因密码为空抛错）
            try:
                setattr(db_user, 'password', password)
                if not getattr(db_user, 'paypassword', None):
                    setattr(db_user, 'paypassword', password)
            except Exception:
                pass
            if ensure_bank:
                db_user = _ensure_bank(db_user)
            _set_user_cache(db_user)
            _save_file_cache(db_user)
            logger.info("令牌来源: 数据库(无登录)", extra={"account": account, "token_source": "database_nologin"})
            return db_user
    except Exception:
        pass
    logger.info("令牌来源: 默认用户(无登录)", extra={"account": account, "token_source": "default_user_nologin"})
    return DEFAULT_USER

class UserLoginError(Exception):
    """用户登录失败异常"""
    def __init__(self, account: str, reason: str):
        self.account = account
        self.reason = reason
        super().__init__(f"用户 {account} 登录失败: {reason}")

class BatchLoginError(UserLoginError):
    """批量登录失败异常"""
    pass

def batch_login_all_cached_users(ensure_bank: bool = True):
    """
    批量登录缓存文件中的所有用户，更新缓存和数据库
    如果任何用户登录失败，立即抛出BatchLoginError异常并终止程序
    
    Args:
        ensure_bank: 是否确保银行账户信息
        
    Returns:
        list: 成功登录的用户对象列表
        
    Raises:
        BatchLoginError: 当任何用户登录失败时抛出
        FileNotFoundError: 当缓存文件不存在时抛出
        json.JSONDecodeError: 当缓存文件格式错误时抛出
    """
    if not _FILE_CACHE_PATH.exists():
        raise FileNotFoundError(f"用户缓存文件不存在: {_FILE_CACHE_PATH}")
    
    try:
        with open(_FILE_CACHE_PATH, 'r', encoding='utf-8') as f:
            cache_data = json.load(f)
    except json.JSONDecodeError as e:
        raise json.JSONDecodeError(f"用户缓存文件格式错误: {e}", e.doc, e.pos)
    
    if "users" not in cache_data:
        raise ValueError(f"用户缓存文件格式不正确，缺少'users'字段: {_FILE_CACHE_PATH}")
    
    users_dict = cache_data["users"]
    if not users_dict:
        logger.warning("用户缓存文件中没有用户数据")
        return []
    
    successful_users = []
    total_users = len(users_dict)
    logger.info(f"开始批量登录 {total_users} 个缓存用户")
    
    for i, (account, user_data) in enumerate(users_dict.items(), 1):
        password = user_data.get('password', '')
        if not password:
            raise BatchLoginError(account, "密码为空")
        
        logger.info(f"[{i}/{total_users}] 正在登录用户: {account}")
        
        # 使用登录接口登录用户
        user = login(account, password)
        if not user:
            raise BatchLoginError(account, "登录接口返回失败")
        
        # 获取passport信息
        user = inference_passport_for_bind(user)
        if not user:
            raise BatchLoginError(account, "passport推断失败")
        
        # 确保银行账户信息
        if ensure_bank:
            user = getMaxhqbBank(user)
        
        # 更新三级缓存
        update_user_cache(user)
        
        successful_users.append(user)
        logger.info(f"[{i}/{total_users}] 用户 {account} 登录成功")
    
    logger.info(f"批量登录完成，成功登录 {len(successful_users)}/{total_users} 个用户")
    return successful_users

if __name__ == "__main__":
    user = get_user_from_store_or_cache("13052919137", "sWX15706")
    print(user)
