"""The memory keeper: twice a day it turns new chats and notes into descriptions and memory cards.

* ``distill`` (a cheap model, task ``memory_extract``) describes every new source and proposes card candidates, each
  with a verbatim quote;
* ``judge`` (a strong model, task ``memory_judge``) decides what is worth keeping, where it belongs, what it replaces
  and what it is linked to;
* ``cards`` keeps the result as Markdown files in the LLM Wiki, which the recall service indexes;
* ``run`` joins them for the cron job and prints the digest of what changed; ``tool`` is the agent's ``memory_card``.
"""
