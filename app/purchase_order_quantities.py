"""Finite quantity comparisons, not general natural-language entailment.

Only explicit count units are considered. Currency, dimensions and bare numbers
are not interchangeable with item quantities; ambiguous counts remain unchecked.
"""
import re

def integer_text(text):
    if re.fullmatch(r'[+-]?\d+',text):return int(text)
    digits={c:n for n,c in enumerate('零一二三四五六七八九')};digits['两']=2
    total=current=0
    for char in text:
        if char in digits:current=digits[char]
        elif char in '十百千':total+=(current or 1)*{'十':10,'百':100,'千':1000}[char];current=0
        else:return None
    return total+current

def explicit_quantities(text):
    # A unit gives the number its dimension: 30元 is never 30件.
    # An Arabic number must not be the numeric tail of a SKU. Chinese numerals
    # can directly follow that tail ("ZX-9十二件") without a separator.
    return {integer_text(m.group(1) or m.group(2)) for m in re.finditer(
        r'(?:(?<![A-Za-z0-9_.-])([+-]?[0-9]+)|(?<![零一二两三四五六七八九十百千])([零一二两三四五六七八九十百千]+))\s*(?:件|个|台|套|箱|包|只|支|本|袋)(?![A-Za-z0-9_])',text)}
