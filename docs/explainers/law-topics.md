# Explainer: how a law gets its topics

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 ([the design](../specs/270102-law-topics.md), [the tests](../research/law-topics.md)). **Supersedes:** none.

> This is an **explainer**. Its job is to build a mental model, and it is authoritative for nothing. The decision is in
> [ADR-0024](../adr/0024-law-topics-by-jev.md), the design in [law topics](../specs/270102-law-topics.md), and the evidence in
> [the tests](../research/law-topics.md). Where this page and any of those disagree, they win. On 2027-01-02 the job is built and
> switched off, and no customer sees topics yet.

## 1. The problem

A tax adviser wants every new tax rule from the Netherlands and the EU, and nothing about fish quotas.

Publishers label their documents, but each in its own way, and for its own filing. A Dutch motion on breaking financial ties
with UNRWA is filed under "budget", because it was tabled in the budget debate. A reader would look for it under foreign
affairs. In a blind test, those labels pointed to the wrong field for one document in five in the gazettes.

So somebody has to read each document and say what it is about. There are 181,548 of them, and about 140 more each day.

## 2. The one idea to hold onto

**The model says how sure it is, and Constanto decides how sure is sure enough.**

Most language models answer with words: "tax, customs". Jev, the model used here, answers with numbers: tax 0.97, customs 0.41,
food 0.01. The words leave nothing to adjust. The numbers can be stored, compared, and cut at any height later.

That height is the **cut-off**. It is 0.90.

## 3. One list for every country

There are 31 topics, such as tax, privacy, and real estate and building. The list is Constanto's own, and each topic has one line on what belongs
there. Every chapter of the EU's directory of law has a place in it, so a Dutch decree and an EU regulation on the same subject
meet under the same name.

The line matters as much as the name. It is part of the question that the model gets, so changing it can change the answers.

## 4. What the model is asked

Jev gets the title and the first 3,500 characters, which is a page or two. Laws say early what they are about, and longer texts
did not give better topics.

It answers two kinds of question at once:

- **31 times yes or no:** is this document really about tax? About customs? About food?
- **Once, multiple choice:** under which topic would a reader look for it?

The two complement each other. The multiple-choice question forces one best answer. The yes/no questions leave room for a second
and third topic, because a law on import duties for cars is about customs and about transport.

## 5. From numbers to topics

The multiple-choice answer becomes the first topic, whatever its probability. For every other topic, code adds up the evidence: the
"yes" probability, plus twice its probability in the multiple-choice question.

Take a made-up regulation on import duties for cars:

| Topic | Yes | Multiple choice | Evidence | Result |
| --- | --- | --- | --- | --- |
| customs | 0.98 | 0.86 | 1.00 | first topic, by multiple choice |
| transport | 0.71 | 0.11 | 0.93 | second topic, above 0.90 |
| tax | 0.55 | 0.03 | 0.61 | left out |

At most three topics stay. If multiple choice says "none of these" and no evidence reaches 0.90, the document has no topic. That is a
valid answer: a page titled "Announcements" is about nothing in particular.

## 6. Why 0.90

The cut-off trades one mistake for another:

- **Low:** more topics, and more wrong ones. The tax adviser gets the fish quotas.
- **High:** fewer wrong ones, and more missed. The adviser does not hear of a tax rule.

Over 960 documents, going from 0.86 to 0.90 took wrong topics from 92 to 70 and lost half a point of the right ones. Going higher
gave less each time. Because every probability is stored, a better cut-off later costs a few minutes of counting and no money.

## 7. Why Jev, and how anyone knows it is right

Claude Sonnet, a general model, was the other candidate. It passes the same test, and it costs $477 for all documents where Jev costs $31.
Jev is a narrower tool: it cannot explain or summarise, and only answers questions that come with fixed answers. Topics need no more than that.

"Right" means that it agrees with two careful readers who did not see its answers. The rules of the last test were fixed before anyone
labelled its documents, so nobody could move the finish line. Jev had lost the test before that one, narrowly, and won the last on new
documents with a better setting.

## 8. The honest tradeoff

- **About one topic in twenty is wrong,** and about a quarter of those that both readers saw are missed.
- **The two readers are a model too:** Claude Opus. No person checked the labels.
- **The UK is untested,** so it starts without topics until its own documents pass.
- **Another company sees the opening text** of each document. All of these texts are public.
- **Constanto depends on one version of one model.** A new version can shift every probability, so it has to pass the test again.

## 9. The whole chain, in one pass

1. A new EU regulation is collected, checked and published. Customers can read it at once.
2. Shortly after, a separate job sends its title and opening text to Jev.
3. Jev returns 31 yes/no probabilities and one for each choice. All are stored.
4. Code adds up the evidence, applies 0.90, and keeps customs and transport.
5. A customer who watches customs gets a message about the new regulation.
6. Months later the cut-off changes. Code counts all topics again from the stored numbers, and Jev is not asked.

A topic is never a change of the law. It leaves the text, its versions and its history untouched.

## 10. Where the truth lives

| Question | Document |
| --- | --- |
| What was decided, and what else was considered? | [ADR-0024](../adr/0024-law-topics-by-jev.md) |
| How will it work, and what will customers see? | [Law topics, the design](../specs/270102-law-topics.md) |
| How was it tested, and what are the scores? | [The tests](../research/law-topics.md) |
| Why not the publishers' labels? | [The earlier design and its result](../archive/270101-law-topics-from-publishers.md#81-the-result) |
