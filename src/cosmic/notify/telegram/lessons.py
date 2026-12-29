"""The lessons of /lesson (T7, the owner's request of 2026-12-25: "one short lesson a day, simple
English, example on a 100 USD account, one question, my answer gets feedback"): a fixed list about
risk, discipline and testing. No AI, no advice about a trade, nothing about where a price will go;
written for this bot, not copied from a book.

The examples keep the owner's own rules for 100 USD (2026-11-10): 2 USD a trade with its costs,
a target twice as far as the stop, 6 USD a day, never a larger size after a loss.

``sums``: an example's arithmetic, as data. ``tests/unit/test_telegram_learn.py`` works each one
out again and finds its result in the lesson, so no lesson can teach a wrong number."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

KIND = "lesson"  # T8: the daily message
AT = 15  # 15:00 UTC, 18:00 the owner's time
LATE = 3  # hours: after a longer stop of the worker, the next one is tomorrow's

RISK, DISCIPLINE, TESTING = "Risk", "Discipline", "Testing"


@dataclass(frozen=True)
class Answer:
    text: str
    says: str  # what the bot answers when it is chosen
    right: bool = False


@dataclass(frozen=True)
class Lesson:
    topic: str
    title: str
    text: str
    example: str
    question: str
    answers: tuple[Answer, Answer, Answer]
    sums: tuple[str, ...] = ()


def right(text: str, says: str) -> Answer:
    return Answer(text, says, True)


# In the order they come: the three topics take turns.
LESSONS: tuple[Lesson, ...] = (
    Lesson(
        RISK,
        "Risk a small part",
        "The first job is to stay in the game. When each trade risks a small part of the money, "
        "a bad row of trades is a bad week, not the end.",
        "ten losses in a row at 2 USD a trade leave 80 of 100 USD. At 10 USD a trade nothing is "
        "left.",
        "You risk 10 USD a trade on 100 USD. How many losses in a row empty the account?",
        (
            Answer("5", "After 5 losses of 10 USD, 50 USD are left. It takes 10."),
            right("10", "10 losses of 10 USD are 100 USD: everything."),
            Answer("50", "That would be true at 2 USD a trade. At 10 USD it takes only 10."),
        ),
        ("100 - 10 * 2 = 80", "100 / 10 = 10", "100 - 5 * 10 = 50", "100 / 2 = 50"),
    ),
    Lesson(
        DISCIPLINE,
        "The same size after a loss",
        "After a loss it is tempting to double the next trade and win it all back at once. It "
        "works until one row of losses is a little longer than the money.",
        "from 2 USD, doubling after every loss: 2, 4, 8, 16 and 32. Five losses cost 62 of 100 "
        "USD, and the sixth trade would need 64.",
        "You just lost 2 USD. By the rules, how much may the next trade risk?",
        (
            Answer("4 USD, to win it back", "That is the first step of doubling. The size stays."),
            right("2 USD, as before", "The last result changes nothing about the next trade."),
            Answer("As much as it takes", "One more loss could end the account."),
        ),
        ("2 + 4 + 8 + 16 + 32 = 62", "2 * 32 = 64"),
    ),
    Lesson(
        TESTING,
        "One win proves nothing",
        "A good result can come from a good rule or from luck. A few trades cannot tell the two "
        "apart: a poor rule has winning days too.",
        "a rule that wins 4 of 10 trades still wins three times in a row about 6 times in 100. "
        "Three wins of 4 USD on 100 USD look great, and say little.",
        "A new rule wins its first 3 trades. What do you know?",
        (
            Answer("It works", "Not yet: luck alone does this about 6 times in 100."),
            Answer(
                "It is ready for more money", "The size waits for proof, and 3 trades are none."
            ),
            right("Almost nothing yet", "It takes many trades to tell a good rule from luck."),
        ),
        ("0.4 * 0.4 * 0.4 * 100 ~ 6",),
    ),
    Lesson(
        RISK,
        "The stop-loss comes first",
        "Before a trade opens, its worst case is already decided: the price where it closes "
        "itself with a loss. The broker holds that stop, so it works while you sleep.",
        "1 ounce bought at 4,000 with its stop at 3,998 loses about 2 USD, 2 % of 100 USD, "
        "whatever happens after.",
        "When is the stop decided?",
        (
            right("Before the trade opens", "Then the loss is known, and calm made the choice."),
            Answer("When the trade starts losing", "Too late: fear or hope would set it then."),
            Answer("Never, I will watch it", "One minute away from the screen can cost it all."),
        ),
        ("(4000 - 3998) * 1 = 2", "2 / 100 * 100 = 2"),
    ),
    Lesson(
        DISCIPLINE,
        "The stop is not moved away",
        "A losing trade whispers: a little more room and I turn. Moving the stop away turns a "
        "small planned loss into a large unplanned one.",
        "a stop 2 USD away, moved to 5 USD away, loses 2.5 times the plan with 1 ounce: 5 of 100 "
        "USD instead of 2.",
        "Your trade is close to its stop. What does the rule say?",
        (
            Answer(
                "Move the stop a little", "That changes the plan when you see it least clearly."
            ),
            Answer("Buy more, it is cheaper now", "Then the same fall costs twice as much."),
            right("Leave the stop where it is", "The loss was accepted before the trade opened."),
        ),
        ("5 / 2 = 2.5",),
    ),
    Lesson(
        TESTING,
        "How many wins, and how large",
        "Many wins feel good, but the win rate alone says little. What counts is wins times "
        "their size, less losses times theirs.",
        "9 wins of 1 USD and 1 loss of 12 USD: 3 USD lost on 100. 4 wins of 4 USD and 6 losses "
        "of 2 USD: 4 USD won.",
        "Which of these two rules is better?",
        (
            Answer(
                "The one with 9 wins of 10", "Its one loss of 12 USD eats all 9 wins, and more."
            ),
            right("The one with 4 wins of 10", "It wins less often, but its wins are larger."),
            Answer("They are the same", "One lost 3 USD, the other won 4."),
        ),
        ("1 * 12 - 9 * 1 = 3", "4 * 4 - 6 * 2 = 4"),
    ),
    Lesson(
        RISK,
        "The stop decides the size",
        "First comes the place of the stop, then the size. A stop further away means a smaller "
        "trade, so the loss stays the same.",
        "with 2 USD at risk on 100 USD and a stop 0.50 USD away, 4 ounces fit. With a stop 2 USD "
        "away, only 1 ounce.",
        "The stop must be 4 USD away, you may risk 2 USD, and the smallest trade is 1 ounce. Now?",
        (
            Answer("Trade 1 ounce anyway", "It would risk 4 USD, twice the rule."),
            Answer("Put the stop 2 USD away", "The market sets the stop's place, not the wish."),
            right("Do not take this trade", "It does not fit the money. Another one will."),
        ),
        ("2 / 0.50 = 4", "2 / 2 = 1", "1 * 4 = 4"),
    ),
    Lesson(
        DISCIPLINE,
        "No trade is a decision too",
        "Most of the time a good rule finds nothing. Waiting costs nothing; a trade out of "
        "boredom always pays its costs.",
        "5 needless trades a day at 0.25 USD of costs are 1.25 USD. In 20 days that is 25 USD, a "
        "quarter of 100.",
        "The rule has shown no setup for two days. What now?",
        (
            right("Wait", "That is the rule at work, not a fault."),
            Answer("Take the best-looking chart", "Without a setup it is a guess that pays costs."),
            Answer("Make the rule looser", "A rule changed out of boredom is no rule."),
        ),
        ("5 * 0.25 = 1.25", "1.25 * 20 = 25", "100 / 4 = 25"),
    ),
    Lesson(
        TESTING,
        "The average trade",
        "Expectancy is what one trade brings on average, with wins, losses and costs. Above zero "
        "a rule can earn over many trades; below zero more trades lose more.",
        "40 wins of 4 USD and 60 losses of 2 USD make 40 USD in 100 trades: 0.40 USD a trade on a "
        "100 USD account.",
        "A rule loses 0.10 USD a trade on average. What do more trades do?",
        (
            right("They lose more", "100 such trades lose about 10 USD."),
            Answer("They win it back", "Each trade adds the same small loss, on average."),
            Answer("Nothing", "The average counts on every trade."),
        ),
        ("40 * 4 - 60 * 2 = 40", "40 / 100 = 0.40", "100 * 0.10 = 10"),
    ),
    Lesson(
        RISK,
        "Twice as far as the stop",
        "When the target is twice as far away as the stop, one win pays for two losses. Then a "
        "rule can be wrong more often than right and still not lose.",
        "with 2 USD at risk, 4 wins and 6 losses of 10 trades make 16 less 12: 4 USD won on 100.",
        "With a target twice as far as the stop, about how many wins of 100 just cover the losses?",
        (
            right("33", "33 wins of 4 USD pay for 66 losses of 2 USD. Costs come on top."),
            Answer("50", "That is for a target as far away as the stop."),
            Answer("66", "Those are the losses that 33 wins pay for."),
        ),
        ("4 * 4 = 16", "6 * 2 = 12", "16 - 12 = 4", "33 * 4 - 66 * 2 = 0"),
    ),
    Lesson(
        DISCIPLINE,
        "The day has an end",
        "A daily loss limit ends the day before anger does. It is decided in the morning, when "
        "nothing has happened yet.",
        "with 6 USD a day and 2 USD a trade, 3 full losses end the day at 94 of 100 USD.",
        "You have lost 5 USD today, the limit is 6, and the next trade risks 2. Is it taken?",
        (
            Answer("Yes, 5 is less than 6", "If it loses, the day stands at 7: past the limit."),
            right("No", "5 and 2 are 7, more than the 6 of the day."),
            Answer("Yes, with 4 USD at risk", "Then the day could end at 9."),
        ),
        ("6 / 2 = 3", "100 - 3 * 2 = 94", "5 + 2 = 7", "5 + 4 = 9"),
    ),
    Lesson(
        TESTING,
        "Prices it has not seen",
        "A rule made to fit last year's prices already knows last year's answers. Only prices it "
        "never saw can test it.",
        "a rule makes +30 USD on 100 in the year it was built on, and -5 USD in the next one. "
        "The second number is the honest one.",
        "Which result counts?",
        (
            Answer("The one it was built on", "There it was fitted to the answers."),
            Answer("The better of the two", "Choosing the better one is fooling yourself."),
            right("The one on new prices", "New prices are the only real test."),
        ),
    ),
    Lesson(
        RISK,
        "Costs are paid every time",
        "The price gap is paid on each trade, won or lost. The more often a rule trades, the more "
        "it must earn first.",
        "with a gap of 0.25 USD and 1 ounce, 20 trades cost 5 USD: 5 % of 100 USD.",
        "The same rule now trades twice as often. What happens to its costs?",
        (
            Answer("They stay the same", "Each trade pays its own gap."),
            Answer("They fall", "More trades are no cheaper."),
            right("They double", "40 trades cost 10 USD instead of 5."),
        ),
        ("20 * 0.25 = 5", "40 * 0.25 = 10", "5 / 100 * 100 = 5"),
    ),
    Lesson(
        DISCIPLINE,
        "Let the target work",
        "Taking a small win early feels safe. But when wins are cut short and losses run to their "
        "stop, the sum turns against you.",
        "5 wins and 5 losses at 2 USD: with wins of 4 USD, 10 USD won on 100. With wins cut at 1 "
        "USD, 5 USD lost.",
        "The trade is 1 USD ahead and the target is 4. What does the plan say?",
        (
            right("Leave stop and target alone", "They were chosen together, as one plan."),
            Answer("Take the 1 USD now", "Done every time, it turns 10 won into 5 lost."),
            Answer("Take the target away", "Then a win may turn back into a loss."),
        ),
        ("5 * 4 - 5 * 2 = 10", "5 * 2 - 5 * 1 = 5"),
    ),
    Lesson(
        TESTING,
        "Test with the costs",
        "A test without costs shows a rule that does not exist. The price gap, the overnight swap "
        "and worse fills belong in every test.",
        "100 trades that make 0.10 USD each look like 10 USD won on 100. With 0.25 USD of costs "
        "each, they are 15 USD lost.",
        "A test shows a small win a trade, without costs. What comes next?",
        (
            Answer("Trade it: it wins", "The costs may be larger than that small win."),
            Answer("Trade it more often", "Then the costs come more often too."),
            right("Test it again with costs", "Only what is left after costs is a result."),
        ),
        ("100 * 0.10 = 10", "100 * 0.25 - 100 * 0.10 = 15"),
    ),
    Lesson(
        RISK,
        "The way back is longer",
        "A loss in % needs a larger win in % to come back, because there is less money left to "
        "win with. Small losses are easy to repair, large ones are not.",
        "100 USD that fall to 50 must double: +100 %, only to be where they began.",
        "You lost 20 of 100 USD. How much must the 80 left win to be back at 100?",
        (
            Answer("20 %", "20 % of 80 is 16 USD: 4 short."),
            right("25 %", "20 USD is a quarter of 80."),
            Answer("100 %", "That is after losing half."),
        ),
        ("(100 - 50) / 50 * 100 = 100", "20 / 80 * 100 = 25", "80 * 20 / 100 = 16", "20 - 16 = 4"),
    ),
    Lesson(
        DISCIPLINE,
        "Write every trade down",
        "Memory keeps the good trades and loses the others. A record shows which trades followed "
        "the rule, and what the rest cost.",
        "20 trades on 100 USD: 14 by the rule made +6 USD, 6 outside it made -9 USD. Together "
        "-3 USD.",
        "What does this record say?",
        (
            right("Trades outside the rule cost 9", "Without them the account would be 6 ahead."),
            Answer("The rule loses money", "The rule's own trades made +6 USD."),
            Answer("20 trades are too many", "The number is not the point: 6 broke the rule."),
        ),
        ("14 + 6 = 20", "9 - 6 = 3"),
    ),
    Lesson(
        TESTING,
        "Losses come in rows",
        "Even a fair rule loses several times in a row, by plain chance. Knowing how often keeps "
        "you from throwing it away too early.",
        "a rule that wins 4 of 10 trades loses five in a row about 8 times in 100: 10 of 100 USD "
        "at 2 USD a trade.",
        "Such a rule has just lost five times in a row. Is it broken?",
        (
            Answer("Yes, stop using it", "Five in a row alone is no proof: it happens by chance."),
            right("Not by that alone", "Its whole record, over many trades, can say it."),
            Answer("No, a win is due now", "The next trade does not know the last five."),
        ),
        ("0.6 * 0.6 * 0.6 * 0.6 * 0.6 * 100 ~ 8", "5 * 2 = 10"),
    ),
    Lesson(
        RISK,
        "Leverage is not the loss",
        "Leverage decides how much money the broker sets aside, not how much a trade loses. Its "
        "danger is the size it makes possible.",
        "1 ounce at 4,000 sets aside 20 USD at 1:200 and 2 USD at 1:2000. With a stop 2 USD away "
        "it loses 2 of 100 USD in both.",
        "Leverage goes from 1:200 to 1:2000, the size stays 1 ounce. The loss at the stop is ...",
        (
            right("the same", "Size and stop decide it, and neither changed."),
            Answer("10 times larger", "Only if you also trade 10 times the size."),
            Answer("10 times smaller", "The margin is smaller, not the loss."),
        ),
        ("4000 / 200 = 20", "4000 / 2000 = 2", "2000 / 200 = 10"),
    ),
    Lesson(
        DISCIPLINE,
        "The plan before the trade",
        "Entry, stop, target, size and the day's limit are known before the trade opens. After "
        "it, there is nothing left to decide in a hurry.",
        "buy 1 ounce at 4,000, stop 3,998, target 4,004: at worst about 2 of 100 USD lost, at "
        "best 4 won.",
        "Which of these is chosen after the trade is open?",
        (
            Answer("The stop", "It is part of the plan, set before."),
            Answer("The target", "It is part of the plan too."),
            right("Neither", "Everything was decided before."),
        ),
        ("(4000 - 3998) * 1 = 2", "(4004 - 4000) * 1 = 4"),
    ),
    Lesson(
        TESTING,
        "Try enough rules and one shines",
        "Test many useless rules and one will look good by luck. That is why each new test must "
        "pass a harder bar than the last.",
        "each useless rule has 5 chances in 100 to look good. Of 20 such rules, at least one does "
        "about 64 times in 100. Trading it with 100 USD is trading luck.",
        "One of 20 tested rules looks very good. What is that worth?",
        (
            Answer("It is the winner: trade it", "With 20 tries, luck alone often finds one."),
            right("It needs a new test", "Prices none of the 20 has seen can tell."),
            Answer("Test 20 more", "Then luck finds another one."),
        ),
        ("(1 - (0.95 ^ 20)) * 100 ~ 64",),
    ),
    Lesson(
        RISK,
        "Two trades the same way",
        "Two buys of gold at the same time are one trade of twice the size: the same fall hits "
        "both.",
        "two buys with 2 USD at risk each: one fall of gold costs 4 of 100 USD at once.",
        "One buy of gold is open and a second buy signal comes. What does a second trade add?",
        (
            Answer("Safety: the risk is spread", "Both fall together, so nothing is spread."),
            Answer("Nothing", "It adds its own 2 USD to the same loss."),
            right("Twice the risk on one move", "4 USD hang on the same price."),
        ),
        ("2 * 2 = 4",),
    ),
    Lesson(
        DISCIPLINE,
        "Not larger after wins",
        "After some wins the hand gets heavy: a larger trade feels earned. One loss at the new "
        "size takes back what many small wins built.",
        "three wins of 4 USD make 112 of 100 USD. One loss at 10 USD, and only 102 are left.",
        "After three wins in a row, how much may the next trade risk by the rules?",
        (
            Answer(
                "10 USD: it is won money", "Won money is your money, and it can go in one trade."
            ),
            right("2 USD, as before", "The size follows the rule, not the mood."),
            Answer("Nothing, a loss is due", "Chance keeps no count of your wins."),
        ),
        ("100 + 3 * 4 = 112", "112 - 10 = 102"),
    ),
    Lesson(
        TESTING,
        "A coin can look clever",
        "Before believing a result, ask how often chance alone would make it. For small numbers "
        "the answer is: often.",
        "a coin lands on heads 6 times or more in 10 throws about 38 times in 100. A rule with 6 "
        "wins of 10 trades on 100 USD has shown no more than a coin.",
        "A rule wins 6 of its first 10 trades. How many more does it need to be believed?",
        (
            Answer("None", "A coin does as well about 38 times in 100."),
            Answer("About 5", "15 trades are still mostly luck."),
            right("A hundred or so, and more", "The robots here must show 100 of their own."),
        ),
        ("(210 + 120 + 45 + 10 + 1) / 1024 * 100 ~ 38", "10 + 5 = 15"),
    ),
    Lesson(
        RISK,
        "A stop can slip",
        "At its stop a trade is closed at the next price there is. When the price jumps, at big "
        "news or over a weekend, that price can be worse.",
        "1 ounce bought at 4,000, its stop at 3,998, closed at 3,997: 3 USD of 100 are lost, not "
        "2.",
        "When is a stop most likely to slip?",
        (
            Answer("In a quiet hour", "Then the next price is close to the last."),
            right("At big news", "The price jumps, and some prices are never traded."),
            Answer("Never: the broker holds it", "It is held, but it is filled at the next price."),
        ),
        ("4000 - 3997 = 3", "4000 - 3998 = 2"),
    ),
    Lesson(
        DISCIPLINE,
        "Stand aside at big news",
        "In the minutes around a big release the price gap widens and the price jumps both ways. "
        "The robots open nothing then.",
        "a gap of 2.00 instead of 0.25 USD: 1 ounce starts 2 USD behind, a whole trade's risk on "
        "100 USD.",
        "Big news comes in 10 minutes and the rule shows a setup. What do the robots do?",
        (
            right("Leave it", "The next setup will have an ordinary price gap."),
            Answer("Open it before the news", "It would stand in the jump from the first minute."),
            Answer("Open it without a stop", "Then nothing would hold the loss."),
        ),
        ("1 * 2.00 = 2",),
    ),
    Lesson(
        TESTING,
        "Demo and real money",
        "A demo fills orders kindly: at once, and at the price asked. With real money some fills "
        "are a little worse, and that counts on every trade.",
        "+10 USD in 50 demo trades on 100 USD. With each fill 0.10 USD worse at 1 ounce, 5 USD "
        "are left.",
        "A demo earned 10 USD. What does it promise for real money?",
        (
            Answer("The same 10 USD", "Real fills cost a little more, on every trade."),
            Answer("More, with real care", "Care changes no price."),
            right("Nothing yet", "It is a passed test, not a promise."),
        ),
        ("50 * 0.10 = 5", "10 - 5 = 5"),
    ),
    Lesson(
        RISK,
        "Nights cost too",
        "A trade kept overnight pays the swap, each night, and three nights at once on one day "
        "of the week.",
        "at 0.30 USD an ounce a night, 1 ounce held for 5 nights costs 1.50 of 100 USD: almost "
        "the 2 USD a trade may lose.",
        "Which trade pays no swap?",
        (
            right("One closed the same evening", "The swap is counted when the broker's day ends."),
            Answer("One that wins", "The swap does not ask who wins."),
            Answer("One with a stop", "The stop holds the loss, not the nights."),
        ),
        ("5 * 0.30 = 1.50",),
    ),
    Lesson(
        RISK,
        "Free money is a cushion",
        "The margin of an open trade is not yours to use until it closes. If the free money runs "
        "out, the broker closes trades by itself, at a bad moment.",
        "a trade of 1 ounce sets 20 of 100 USD aside at 1:200. Four such trades leave only 20 "
        "free: a fall of 5 USD in gold takes all of it.",
        "Which should end a losing trade?",
        (
            Answer("The broker, when money is out", "That is the largest loss there is."),
            right("Your own stop", "Small, planned, and long before the money is out."),
            Answer("Hope", "Hope has never closed a trade."),
        ),
        ("4000 / 200 = 20", "100 - 4 * 20 = 20", "4 * 5 = 20"),
    ),
    Lesson(
        RISK,
        "One number for every trade",
        "R is what a trade loses at its stop. Counted in R, a small trade and a large one can be "
        "compared, and so can two robots.",
        "with 2 of 100 USD at risk, +4 USD is +2 R. With 100 of 10,000 USD at risk, +50 USD is "
        "only +0.5 R.",
        "Which trade was better by its own risk?",
        (
            right("+4 USD with 2 at risk", "+2 R: twice what was at risk."),
            Answer("+50 USD with 100 at risk", "More USD, but only half of what was at risk."),
            Answer("They are equal", "+2 R and +0.5 R are not."),
        ),
        ("4 / 2 = 2", "50 / 100 = 0.5"),
    ),
)


def told(n: int) -> str:
    """A lesson in words, with its question and the three answers to choose from."""
    lesson = LESSONS[n - 1]
    return "\n".join(
        [
            f"🎓 Lesson {n} of {len(LESSONS)} · {lesson.topic}: {lesson.title}",
            lesson.text,
            "",
            f"Example (100 USD account): {lesson.example}",
            "",
            f"Question: {lesson.question}",
            *(f"{i}) {a.text}" for i, a in enumerate(lesson.answers, start=1)),
        ]
    )


def message(n: int) -> dict[str, Any]:
    """The daily message as it is stored: the portal shows its text; the bot adds the buttons."""
    return {"text": f"{told(n)}\n\nAnswer it in Telegram: /lesson.", "lesson": n}


def number_on(day: date) -> int:
    """The lesson of a day, from 1: the next one each day, all of them before any comes again."""
    return day.toordinal() % len(LESSONS) + 1
