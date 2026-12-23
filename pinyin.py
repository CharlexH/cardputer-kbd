"""Offline CJK-to-Pinyin converter & mixed Chinese/English segmenter for pure HID typing.

Uses the compressed 20,992-character Unicode table (pinyin_data.py) plus a curated
dictionary of high-frequency Mandarin polyphones (地/乐/行/重/长/觉/便/都/朝/还/发/调/角/会...).
Zero external dependencies, <0.5 MB RAM, <1 ms per utterance.
"""

import base64
from dataclasses import dataclass
import re
from typing import List, Optional
import zlib

from pinyin_data import PINYIN_B85

_TABLE: Optional[List[str]] = None

# Strip SenseVoice metadata tags like <|zh|><|NEUTRAL|><|Speech|><|woitn|>
_TAG_RE = re.compile(r'<\|[^|]*\|>')

# Curated high-frequency Chinese polyphone words (longest-match applied first)
POLYPHONES = {
    # 地 (di vs de)
    '高德地图': 'gaodeditu',
    '百度地图': 'baiduditu',
    '流浪地球': 'liulangdiqiu',
    '目的地': 'mudidi',
    '地球': 'diqiu',
    '地铁': 'ditie',
    '地图': 'ditu',
    '地址': 'dizhi',
    '地方': 'difang',
    '地区': 'diqu',
    '地点': 'didian',
    '地面': 'dimian',
    '地下': 'dixia',
    '地板': 'diban',
    '地段': 'diduan',
    '地道': 'didao',
    '土地': 'tudi',
    '本地': 'bendi',
    '外地': 'waidi',
    '各地': 'gedi',
    '场地': 'changdi',
    '基地': 'jidi',
    '原地': 'yuandi',
    '天地': 'tiandi',
    '湿地': 'shidi',
    '草地': 'caodi',
    '雪地': 'xuedi',
    '营地': 'yingdi',
    '领地': 'lingdi',
    '产地': 'chandi',
    '圣地': 'shengdi',
    '大地': 'dadi',
    '内地': 'neidi',
    '工地': 'gongdi',
    '墓地': 'mudi',
    '营地': 'yingdi',
    # 乐 (yue vs le)
    '音乐': 'yinyue',
    '网易云音乐': 'wangyiyunyinyue',
    'QQ音乐': 'QQ yinyue',
    '乐队': 'yuedui',
    '乐器': 'yueqi',
    '乐曲': 'yuequ',
    '乐团': 'yuetuan',
    '乐章': 'yuezhang',
    '乐谱': 'yuepu',
    '交响乐': 'jiaoxiangyue',
    '轻音乐': 'qingyinyue',
    '古典乐': 'gudianyue',
    '流行乐': 'liuxingyue',
    '声乐': 'shengyue',
    '器乐': 'qiyue',
    '快乐': 'kuaile',
    '欢乐': 'huanle',
    '娱乐': 'yule',
    '可乐': 'kele',
    '乐园': 'leyuan',
    # 行 (hang vs xing)
    '银行': 'yinhang',
    '招商银行': 'zhaoshangyinhang',
    '工商银行': 'gongshangyinhang',
    '建设银行': 'jiansheyinhang',
    '中国银行': 'zhongguoyinhang',
    '农业银行': 'nongyeyinhang',
    '交通银行': 'jiaotongyinhang',
    '行业': 'hangye',
    '排行': 'paihang',
    '排行榜': 'paihangbang',
    '同行': 'tonghang',
    '行情': 'hangqing',
    '外行': 'waihang',
    '内行': 'neihang',
    '换行': 'huanhang',
    '分行': 'fenhang',
    '支行': 'zhihang',
    '总行': 'zonghang',
    '车行': 'chehang',
    '商行': 'shanghang',
    '发行': 'faxing',
    '旅行': 'lvxing',
    '出行': 'chuxing',
    '运行': 'yunxing',
    '执行': 'zhixing',
    '进行': 'jinxing',
    '流行': 'liuxing',
    '行为': 'xingwei',
    '行动': 'xingdong',
    '步行': 'buxing',
    '骑行': 'qixing',
    '通行': 'tongxing',
    '行不行': 'xingbuxing',
    # 重 (chong vs zhong)
    '重庆': 'chongqing',
    '重新': 'chongxin',
    '重复': 'chongfu',
    '重启': 'chongqi',
    '重置': 'chongzhi',
    '重装': 'chongzhuang',
    '重播': 'chongbo',
    '重温': 'chongwen',
    '重叠': 'chongdie',
    '重逢': 'chongfeng',
    '重演': 'chongyan',
    '重要': 'zhongyao',
    '重量': 'zhongliang',
    '重点': 'zhongdian',
    '严重': 'yanzhong',
    '尊重': 'zunzhong',
    # 长 (chang vs zhang)
    '长城': 'changcheng',
    '长江': 'changjiang',
    '长沙': 'changsha',
    '长春': 'changchun',
    '长安': 'changan',
    '长度': 'changdu',
    '长途': 'changtu',
    '长假': 'changjia',
    '长辈': 'zhangbei',
    '长大': 'zhangda',
    '成长': 'chengzhang',
    '增长': 'zengzhang',
    '家长': 'jiazhang',
    '校长': 'xiaozhang',
    '队长': 'duizhang',
    '市长': 'shizhang',
    '部长': 'buzhang',
    '船长': 'chuanzhang',
    '站长': 'zhanzhang',
    '馆长': 'guanzhang',
    '董事长': 'dongshizhang',
    # 觉 (jiao vs jue)
    '睡觉': 'shuijiao',
    '午觉': 'wujiao',
    '懒觉': 'lanjiao',
    '觉得': 'juede',
    '感觉': 'ganjue',
    '视觉': 'shijue',
    '听觉': 'tingjue',
    '觉醒': 'juexing',
    # 便 (pian vs bian)
    '便宜': 'pianyi',
    '方便': 'fangbian',
    '便利': 'bianli',
    '便利店': 'bianlidian',
    '随便': 'suibian',
    '顺便': 'shunbian',
    # 都 (du vs dou)
    '成都': 'chengdu',
    '首都': 'shoudu',
    '都市': 'dushi',
    '都会': 'duhui',
    '古都': 'gudu',
    '京都': 'jingdu',
    '魔都': 'modu',
    '帝都': 'didu',
    '都是': 'doushi',
    '都有': 'douyou',
    '都要': 'douyao',
    '都能': 'douneng',
    '都会': 'douhui',
    # 朝 (chao vs zhao)
    '朝阳': 'chaoyang',
    '朝鲜': 'chaoxian',
    '朝代': 'chaodai',
    '唐朝': 'tangchao',
    '宋朝': 'songchao',
    '明朝': 'mingchao',
    '清朝': 'qingchao',
    '汉朝': 'hanchao',
    '朝向': 'chaoxiang',
    '王朝': 'wangchao',
    # 还 (hai vs huan)
    '还是': 'haishi',
    '还有': 'haiyou',
    '还要': 'haiyao',
    '还没': 'haimei',
    '还能': 'haineng',
    '还好': 'haihao',
    '归还': 'guihuan',
    '还给': 'huangei',
    '还款': 'huankuan',
    '还原': 'huanyuan',
    '退还': 'tuihuan',
    '返还': 'fanhuan',
    # 调 (tiao vs diao)
    '空调': 'kongtiao',
    '调节': 'tiaojie',
    '调整': 'tiaozheng',
    '调试': 'tiaoshi',
    '调音': 'tiaoyin',
    '调料': 'tiaoliao',
    '调查': 'diaocha',
    '调用': 'diaoyong',
    '调度': 'diaodu',
    '强调': 'qiangdiao',
    '单调': 'dandiao',
    '格调': 'gediao',
    '音调': 'yindiao',
    # 载 / 处 / 发 / 角 / 会 / 好 / 少 / 着 / 厦 / 单 / 什 / 应 / 为 / 传 / 藏 / 差
    '下载': 'xiazai',
    '加载': 'jiazai',
    '车载': 'chezai',
    '装载': 'zhuangzai',
    '卸载': 'xiezai',
    '负载': 'fuzai',
    '记载': 'jizai',
    '处理': 'chuli',
    '处置': 'chuzhi',
    '处方': 'chufang',
    '相处': 'xiangchu',
    '到处': 'daochu',
    '好处': 'haochu',
    '用处': 'yongchu',
    '住处': 'zhuchu',
    '出发': 'chufa',
    '发现': 'faxian',
    '发送': 'fasong',
    '发展': 'fazhan',
    '头发': 'toufa',
    '理发': 'lifa',
    '角色': 'juese',
    '主角': 'zhujue',
    '配角': 'peijue',
    '角落': 'jiaoluo',
    '角度': 'jiaodu',
    '三角': 'sanjiao',
    '会计': 'kuaiji',
    '开会': 'kaihui',
    '会议': 'huiyi',
    '会员': 'huiyuan',
    '爱好': 'aihao',
    '好奇': 'haoqi',
    '好看': 'haokan',
    '好吃': 'haochi',
    '好玩': 'haowan',
    '好用': 'haoyong',
    '多少': 'duoshao',
    '少年': 'shaonian',
    '少女': 'shaonv',
    '着急': 'zhaoji',
    '着火': 'zhaohuo',
    '睡着': 'shuizhao',
    '看着': 'kanzhe',
    '听着': 'tingzhe',
    '厦门': 'xiamen',
    '大厦': 'dasha',
    '单车': 'danche',
    '简单': 'jiandan',
    '菜单': 'caidan',
    '订单': 'dingdan',
    '什么': 'shenme',
    '为什么': 'weishenme',
    '因为': 'yinwei',
    '作为': 'zuowei',
    '以为': 'yiwei',
    '应该': 'yinggai',
    '应用': 'yingyong',
    '答应': 'daying',
    '回应': 'huiying',
    '传说': 'chuanshuo',
    '传输': 'chuanshu',
    '传记': 'zhuanji',
    '西藏': 'xizang',
    '宝藏': 'baozang',
    '收藏': 'shoucang',
    '隐藏': 'yincang',
    '差不多': 'chabuduo',
    '出差': 'chuchai',
    '差评': 'chaping',
    '差别': 'chabie',
    '免费': 'mianfei',
    '密码': 'mima',
    '连接': 'lianjie',
    '蓝牙': 'lanya',
    '电视': 'dianshi',
    '电视剧': 'dianshiju',
    '电影': 'dianying',
    '导航': 'daohang',
    '搜索': 'sousuo',
    '打开': 'dakai',
    '关闭': 'guanbi',
    '声音': 'shengyin',
    '音量': 'yinliang',
    '播放': 'bofang',
    '暂停': 'zanting',
    '下一首': 'xiayishou',
    '上一首': 'shangyishou',
    '火车站': 'huochezhan',
    '飞机场': 'feijichang',
    '机场': 'jichang',
    '停车场': 'tingchechang',
    '加油站': 'jiayouzhan',
    '充电站': 'chongdianzhan',
    '高速': 'gaosu',
    '服务区': 'fuwuqu',
}
_POLY_MAX_LEN = max(len(k) for k in POLYPHONES)

# Clause/punctuation characters that split Chinese IME phrases cleanly
_CN_CLAUSE_SEPS = set('，。、；：！？,.;!?\n\r\t ')
_TRAILING_PUNCT = '。，、！？.,!?;:；：“”"\' '

# Map full-width ASCII / punctuation for English-only text
_FULLWIDTH_MAP = str.maketrans({
    '，': ',', '。': '.', '！': '!', '？': '?', '：': ':', '；': ';',
    '（': '(', '）': ')', '【': '[', '】': ']', '“': '"', '”': '"',
    '‘': "'", '’': "'", '、': ',', '—': '-', '－': '-', '　': ' ',
})


def _load_table() -> List[str]:
    global _TABLE
    if _TABLE is None:
        raw = zlib.decompress(base64.b85decode(PINYIN_B85)).decode('ascii')
        _TABLE = raw.split(',')
    return _TABLE


def is_cjk(ch: str) -> bool:
    cp = ord(ch)
    return 0x4E00 <= cp <= 0x9FFF


def clean_asr_text(text: str, strip_trailing_punct: bool = True) -> str:
    """Remove SenseVoice <|...|> tags and normalize whitespace / trailing punctuation."""
    s = _TAG_RE.sub('', text or '')
    s = re.sub(r'\s+', ' ', s).strip()
    if strip_trailing_punct:
        s = s.rstrip(_TRAILING_PUNCT)
    return s


def cjk_phrase_to_pinyin(phrase: str) -> str:
    """Convert a pure CJK string to continuous lowercase IME pinyin (with polyphones)."""
    table = _load_table()
    out: List[str] = []
    i = 0
    n = len(phrase)
    while i < n:
        matched = False
        for length in range(min(_POLY_MAX_LEN, n - i), 1, -1):
            sub = phrase[i : i + length]
            py = POLYPHONES.get(sub)
            if py is not None:
                out.append(py.replace(' ', ''))
                i += length
                matched = True
                break
        if matched:
            continue
        ch = phrase[i]
        if is_cjk(ch):
            out.append(table[ord(ch) - 0x4E00])
        i += 1
    return ''.join(out)


@dataclass(frozen=True)
class TypingSegment:
    kind: str           # 'pinyin' | 'ascii'
    text: str           # ASCII string to type via HID
    commit_space: bool  # Whether to press Space after typing to commit IME candidate
    source: str         # Original substring for UI display


def text_to_hid_segments(text: str, auto_space: bool = True, strip_trailing_punct: bool = True) -> List[TypingSegment]:
    """Convert arbitrary Chinese / English / mixed ASR text into pure-HID typing segments.

    - Pure English/ASCII -> typed verbatim without extra Space.
    - Chinese clauses -> converted to IME pinyin; split on clause punctuation so
      each phrase commits cleanly on TV / car head unit / mobile IMEs.
    - Mixed Chinese + digits/English (e.g. '流浪地球2') -> commits 'liulangdiqiu'
      with Space before typing '2' so digits don't accidentally pick a candidate!
    """
    cleaned = clean_asr_text(text, strip_trailing_punct=strip_trailing_punct)
    if not cleaned:
        return []

    has_any_cjk = any(is_cjk(ch) for ch in cleaned)
    if not has_any_cjk:
        ascii_only = cleaned.translate(_FULLWIDTH_MAP)
        ascii_only = ''.join(ch for ch in ascii_only if 0x20 <= ord(ch) <= 0x7E)
        if not ascii_only:
            return []
        return [TypingSegment(kind='ascii', text=ascii_only, commit_space=False, source=cleaned)]

    segments: List[TypingSegment] = []
    i = 0
    n = len(cleaned)
    while i < n:
        ch = cleaned[i]
        if is_cjk(ch):
            j = i
            while j < n and is_cjk(cleaned[j]):
                j += 1
            src = cleaned[i:j]
            py = cjk_phrase_to_pinyin(src)
            if py:
                segments.append(TypingSegment(kind='pinyin', text=py, commit_space=auto_space, source=src))
            i = j
        elif ch in _CN_CLAUSE_SEPS:
            # Clause separator between Chinese phrases: don't type stray punctuation into search boxes
            i += 1
        else:
            j = i
            while j < n and not is_cjk(cleaned[j]) and cleaned[j] not in _CN_CLAUSE_SEPS:
                j += 1
            raw = cleaned[i:j].translate(_FULLWIDTH_MAP)
            raw = ''.join(c for c in raw if 0x20 <= ord(c) <= 0x7E)
            if raw:
                segments.append(TypingSegment(kind='ascii', text=raw, commit_space=False, source=cleaned[i:j]))
            i = j

    return segments
