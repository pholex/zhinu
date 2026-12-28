"""给用户看和听的话用哪种语言：中文或英文。

只管「人看到、听到的那一面」——卡片、同意框、她嘴上说的固定句子。给模型的提示词不分语言，一直是中文：
行为是按那一套调出来的，换一套等于换一个产品；要模型用什么语言对用户说话，由 reply_rule 加一句交代。
排障记录也不分语言。

启动时定一次（live.py 的 --lang；auto 看系统的首选语言，中文用中文，其余用英文），之后不变。
"""
from __future__ import annotations

ENGLISH = False


def t(zh: str, en: str) -> str:
    """两种语言各写一句，取当前用的那句。"""
    return en if ENGLISH else zh


def reply_rule() -> str:
    """加在提示词末尾的一句：对用户说的话、写给用户看的字用哪种语言。"""
    rule = "\n\n用户说哪种语言，你对他说的话、写给他看的字（say、ask、done、任务名）就用哪种语言。"
    if ENGLISH:
        rule += "这位用户的电脑是英文环境：听不出他说的是哪种语言时用英语；系统交给你转告的话是英文的，照原文说，不要译成中文。"
    return rule
