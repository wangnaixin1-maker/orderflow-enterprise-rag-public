"""Small linguistic helpers, not an entity database or a fact-generating model."""
import re

ASK = re.compile(r'哪里|哪儿|何处|多少|什么|怎么|如何|几|谁')
PRONOUN = re.compile(r'^(他|她|它|其)(?=是|的|有|来自|在|去|回|'+ASK.pattern+r')')
LIVE = re.compile(r'库存|订单|报表|商品列表|商品价格')


def normalize_fact_question(question):
    text=re.sub(r'^(?:请问|我想知道|我想了解|告诉我|请介绍一下)\s*','',question).strip(' ，,。？?')
    # e.g. "文档名说明文档名是什么"; no document-specific word or answer is encoded.
    text=re.sub(r'^(.{1,24}?)(?:规定|说明|描述)\1(?=是|来自|在)',r'\1',text)
    return text


def fact_subject(question):
    text=normalize_fact_question(question);match=ASK.search(text)
    if not match:return None
    prefix=text[:match.start()]
    subject=re.split(r'是|来自|的|在|有',prefix,maxsplit=1)[0].strip()
    if not subject or len(subject)>32 or re.search(r'[，,。！？?！；;\s]|以及|和|与',subject):return None
    if subject in {'你','我','我们','你们','系统','OrderFlow','这','那'}:return None
    return subject


def resolve_fact_question(question,history):
    """Only human questions/approved metadata supply a follow-up subject."""
    text=normalize_fact_question(question)
    pronoun=PRONOUN.match(text)
    short=bool(re.match(r'^(?:怎么|如何)',text))
    if pronoun or short:
        for item in reversed(history):
            if item.get('role')!='user':continue
            candidate=(item.get('chat_context') or {}).get('query') or item.get('content','')
            if LIVE.search(candidate):continue
            subject=fact_subject(candidate)
            if subject and subject not in {'他','她','它','其'}:
                return subject+(text[pronoun.end():] if pronoun else text),False
        return text,True
    return text,False


def aligned_excerpts(question,evidence):
    """Literal question anchors select bounded original sentences, never invented values.

    If wording cannot be aligned, leave interpretation to the answer contract. No RRF
    cutoff, city/person field catalogue, or first-candidate-as-answer fallback is used.
    """
    text=normalize_fact_question(question);subject=fact_subject(text);ask=ASK.search(text)
    if not subject or subject in {'他','她','它','其'} or ask is None:return []
    prefix=text[:ask.start()];suffix=text[ask.end():].strip(' ，,。？?')
    output=[]
    for item in evidence:
        for sentence in re.split(r'[。！？!\n]',item['text']):
            sentence=sentence.strip()
            if not sentence or len(sentence)>400 or subject not in sentence:continue
            if ask.group() in {'怎么','如何'}:
                # Chinese directional complements/particles do not name a new fact.
                relation=re.sub(r'[到了的去？?\s]','',text[ask.end():])
                if relation and relation in re.sub(r'[到了的去\s]','',sentence):
                    output.append({'source_id':item['source_id'],'quote':sentence,'value':sentence,'relation':'METHOD'})
                    break
                continue
            start=sentence.find(prefix)
            if start<0:continue
            tail=sentence[start+len(prefix):]
            if suffix:
                end=tail.find(suffix)
                if end<1:continue
                value=tail[:end].strip(' ，,：:')
                if ask.group() in {'几','多少'}:value=re.split(r'[，,；;]',value)[-1].strip()
            else:value=tail.strip(' ，,：:')
            if not value:continue
            output.append({'source_id':item['source_id'],'quote':sentence,'value':value})
            break
    return output


def missing_count_basis(question,evidence):
    """A mentioned relative/item is not a complete count of the requested set."""
    match=re.search(r'有(?:几|多少)(?:个|位|名|件|种)?(.+?)[？?。]*$',question)
    if not match:return False
    relation=match.group(1).strip(' ，,。？?')
    if not relation:return False
    numerals=r'(?:[0-9]+|[零一二两三四五六七八九十百千]+)'
    pattern=numerals+r'\s*(?:个|位|名|件|种)?\s*'+re.escape(relation)
    return not any(re.search(pattern,e['text']) for e in evidence)
