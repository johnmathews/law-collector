# The FCA Handbook: a day asks for the chapters that are due

The first copy (run 80, 2 January 2027, from 03:13 CET) got 246 answers in its first 52 minutes, and a whole copy has 2,339. At that
pace it takes 8 hours and more, and the worker makes one run at a time. So a daily copy cannot ask for everything.

1. **What slows it down is the API's bad minutes,** not the size of a chapter: 20 to 30 seconds an answer, then a 504 with a
   `Retry-After` of 120 seconds. We always wait as long as it asks.
2. **A day asks for** the glossary, both trees, chapters with a new date, new ones, those that were not there, and a seventh of the
   others. That is about 380 requests.
3. **Why a slow pass:** in SUP 16, 55 of 111 sections have a date in the tree that is older than their newest rule. So the tree may
   miss a change. Such a change is seen up to 7 days late, and a reader must not date it more surely than that.
4. **Why a week of lag on a date:** a date is the day of the change, and nobody knows yet how late a change is entered.
5. **Up to one in twenty chapters of each list may answer 404.** The limit was 20 in all, and about 23 chapters of the Handbook do so
   for good, most of them old lists of powers.

Still to find out, from two whole copies: how often the tree's dates miss a change. Then the slow pass can become slower or must
become faster.

## The first copy, and revoked standards

The first copy (03:13 to 06:17 CET, by hand) asked all 2,339 questions and was not complete. Two requests failed, and **76 standards answered with an
empty list**, which our code called an error. They are no fault: the FCA's own list marks 74 of them as revoked or deleted. The Handbook
says the same with a 404, so nobody had looked for it.

- **Decision:** an empty standard that the list calls revoked or deleted is an answer, and does not count against a limit. A higher limit was the other way,
  but their number grows with each instrument that the FCA revokes: from 67 allowed to 76 found, before the first day.
- **An empty one without such a mark counts as not there.** Two are so. It is asked every day, as it can be a fault.
- **Three standards are marked as revoked and do have a text.** So the mark alone does not decide, and each is asked all the same.
