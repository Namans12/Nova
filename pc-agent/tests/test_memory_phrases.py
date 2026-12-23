from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from voice_pc_agent.memory_phrases import looks_secret, parse  # noqa: E402


class PhraseTests(unittest.TestCase):
    def check(self, action: str | None, cases: dict[str, str | None]) -> None:
        for said, text in cases.items():
            with self.subTest(said=said):
                found = parse(said)
                self.assertEqual(found and found.action, action)
                if text is not None:
                    self.assertEqual(found.text, text)

    def test_saving(self) -> None:
        self.check("save", {
            "Remember that I live in Delhi.": "I live in Delhi",
            "remember I like aisle seats": "I like aisle seats",
            "please remember: the wifi is slow upstairs": "the wifi is slow upstairs",
            "Can you remember that my car is parked on level 3?": "my car is parked on level 3",
            "could you please remember my car is on level 3": "my car is on level 3",
            "Nova, remember that Sam's birthday is 5 May": "Sam's birthday is 5 May",
            "make a note that the plumber comes on Friday": "the plumber comes on Friday",
            "don't forget that I'm allergic to nuts": "I'm allergic to nuts",
            "Don’t forget that I'm allergic to nuts": "I'm allergic to nuts",
            "remember to buy milk": "Remember to buy milk",
            "don't forget to buy milk": "Remember to buy milk",
            "remember that what I like is tea": "what I like is tea",
            "remember that how you did that was wrong": "how you did that was wrong",
            "can you remember my flight leaves at six": "my flight leaves at six",
            "can you remember the plumber comes on Friday": "the plumber comes on Friday",
            "can you remember the meeting starts at 3": "the meeting starts at 3",
            "can you remember I parked on level 3": "I parked on level 3",
            "can you remember I hate mushrooms": "I hate mushrooms", "can you remember Sam snores": "Sam snores",
            "I want you to remember that I live in Delhi": "I live in Delhi",
            "um also remember that I live in Delhi": "I live in Delhi", "and remember that I like tea": "I like tea",
            "make a note to buy milk": "Remember to buy milk", "note that I live in Delhi": "I live in Delhi",
            "remember I watch cooking shows on YouTube": "I watch cooking shows on YouTube",
            "note to self buy milk": "buy milk", "make a note to self buy milk": "buy milk", "note to self: call Raj": "call Raj",
            "can you remember my son plays football": "my son plays football",
            "can you remember my sister speaks French": "my sister speaks French",
            "remember this: the spare key is with Raj": "the spare key is with Raj",
            "remember that the song is called Tum Hi Ho": "the song is called Tum Hi Ho",
        })

    def test_steps(self) -> None:
        self.check("steps", {said: None for said in (
            "remember how you did that", "Please remember how you did this.", "can you remember how you did it?",
            "remember how to do that next time", "save those steps",
        )})

    def test_asking(self) -> None:
        self.check("ask", {
            "What do you remember about my car?": "my car", "what do you remember": "",
            "what do you remember about me": "", "what do you know about me": "",
            "tell me what you remember about my flight": "my flight", "do you remember where I parked": "where I parked",
            "you remember where I parked": "where I parked",  # Alexa's "do {command}" drops the first word
            "can you remember my birthday?": "my birthday", "can you remember where I parked": "where I parked",
            "can you remember Sam's birthday": "Sam's birthday", "can you remember the name of my dentist": "the name of my dentist",
            "can you tell me what you remember about Sam": "Sam",
            "what did I ask you to remember about Sam": "Sam", "do you remember that I live in Delhi": "I live in Delhi",
            "what do you remember about the song on youtube": "the song on youtube",
        })

    def test_forgetting(self) -> None:
        self.check("forget", {
            "Forget that I live in Delhi": "I live in Delhi", "please forget about my old car.": "my old car",
            "can you forget my dentist appointment": "my dentist appointment",
            "delete the note about my car": "my car", "forget what I said about Sam": "Sam",
        })
        self.check("forget", {
            "forget that Google is my employer": "Google is my employer", "forget that what I like is tea": "what I like is tea",
            "forget that order 45 is late": "order 45 is late", "forget that my book is due": "my book is due",
        })
        self.check("forget_steps", {
            "forget how to message Sam": "message Sam", "forget the steps for playing music": "playing music",
        })

    def test_unclear_requests_change_nothing(self) -> None:
        self.check("unclear", {said: None for said in (
            "forget it", "forget that", "Forget about it.", "forget everything", "forget all my notes",
            "forget everything about me", "forget everything that I told you", "forget all that", "remember that", "remember this", "remember", "don't forget that", "don't forget",
            "never forget this", "remember this page", "remember that song", "remember that is my car", "forget it all",
            "forget the whole thing", "forget the last one", "forget that never mind",
        )})

    def test_other_requests_go_to_the_model(self) -> None:
        self.check(None, {said: None for said in (
            "", "open chrome", "book it, and remember I like aisle seats", "what do you know about Paris",
            "remember when we went to Goa", "remember that time we went to Goa", "I forget where I put my keys",
            "forget it, just open chrome", "forget it just open chrome", "forget that, open spotify",
            "remind me to call mum at five", "search for how to remember names", "set a reminder",
            "forget that open chrome", "forget that and play some music", "forget what I said open chrome",
            "forget that just open chrome", "forget about that and open spotify", "remember that and open chrome",
            # Alexa's "play {command}" drops the first word.
            "remember the time on youtube", "Remember Me on YouTube", "forget you by ceelo green on youtube",
            "don't forget me on youtube", "forget the last one play Kishore Kumar on YouTube",
            "forget that and book a cab", "forget that check my email", "forget that please open chrome",
            "forget that switch to chrome", "forget that take a screenshot", "forget that remind me at five",
            "forget that let's watch something", "forget that can you check the weather", "forget that actually open spotify",
            "forget that I want to hear music", "forget that what's the weather", "forget that what is the time",
            "add a note to my shopping list", "add a note to the calendar saying dentist at five", "save a note to my desktop",
            "make a note to my boss", "add a note saying hello in notepad", "note that down", "make a note that says hi in Word",
            "what do you know about my disk space", "do you remember to lock the pc",
            "how do people forget things", "write a note about Delhi", "forgetful person synonyms",
        )})


class SecretTests(unittest.TestCase):
    def test_secrets(self) -> None:
        for text in (
            "my password is hunter2", "the wifi password is sunflower", "password: Tr0ub4dor",
            "the password for the guest wifi is BlueHouse", "I changed my password to monkey", "my PIN is 1234",
            "my pin is one two three four", "my card pin number is 9 8 7 6", "the CVV is 123",
            "my passphrase is correct horse battery staple", "the recovery phrase is apple river stone",
            "my api key is sk-abc123def456ghi789", "the token is ghp_abcdefghijklmnopqrstuvwxyz0123456789",
            "my card is 4111 1111 1111 1111", "4111-1111-1111-1111",
            "four one one one one one one one one one one one one one one one is my card",
            "use AKIAIOSFODNN7EXAMPLE", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcdefghijk",
            "my password is blue monkey dragon", "the wifi password is sunny day", "my password hunter2", "my pass word is monkey",
            "my password's hunter2", "monkey is my wifi password", "type my password hunter2 into the login box",
            "my password for gmail is blue monkey", "my pin 4821", "my pins are 4821 and 5512", "my pin is four thousand eight hundred twenty one", "my pin is twelve thirty four", "my pin is forty two eleven",
            "my pass phrase is blue sky", "forty one eleven eleven eleven eleven eleven eleven eleven",
            "my password manager password is hunter2", "my password is on the fridge and it is hunter2",
            "my wifi password was changed to sunflower", "sunflower is the password for the wifi",
            "my password manager is Bitwarden and the master password is sunflower", "the wifi password is strong coffee",
            "my password is old mcdonald 42", "my password is when pigs fly", "the password should be sunflower",
            "my pwd is hunter2", "my pincode is 4821", "my pin is double four double seven", "my card pin is triple nine one",
            "log in to netflix, use sunflower as the password", "open my password manager, its password is hunter2",
            "the password's under the mat, it's hunter2", "my password for gmail hunter2", "my password, hunter2",
            "it is xK9dPq27LmZr84TbVw31Yh", "the login code is 482913",
        ):
            self.assertTrue(looks_secret(text), text)

    def test_ordinary_notes(self) -> None:
        for text in (
            "I live in Delhi", "my password manager is Bitwarden", "the wifi password is on the fridge",
            "the password's written on the router, in the hall", "my password has expired", "the password for the wifi is with Raj",
            "change my password for gmail before Friday", "email Raj about the password reset", "I forgot my password",
            "the wifi password is wrong", "my password was changed on Monday", "double glazing is due on Friday",
            "my password expires in March", "the password to the wifi is written on the router", "change my password on Friday",
            "I need to reset my password", "my passwords are in Bitwarden", "I pinned the map", "my safety pin is in drawer 3", "my sister wears a gold pin",
            "my car is on level 3", "Sam's phone number is +91 98765 43210", "my flight is AI 302 at 6 45",
            "the pin on the map is wrong", "my book is due on Friday", "the postcode is 110001",
            "order number 1234567890123", "my dress code is casual", "the door code is broken",
            "my website is https://example.com/a/b1c2d3e4f5g6h7i8j9k0l1m2n3", "the token ring network is old",
        ):
            self.assertFalse(looks_secret(text), text)


if __name__ == "__main__":
    unittest.main()
