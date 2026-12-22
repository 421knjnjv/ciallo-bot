import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from plugins.persona.social import followup, other_thread, addressed_elsewhere, emotional_score

class SocialTests(unittest.TestCase):
    def test_followup(self):
        p = {'user_id': 1, 'text': '那为什么呢？'}
        self.assertTrue(followup(p, ('1', 100), 110))
        self.assertFalse(followup(p, ('2', 100), 110))
        self.assertFalse(followup(p, ('1', 100), 150))
        self.assertFalse(followup(dict(p, text='嗯嗯'), ('1', 100), 110))
        self.assertFalse(followup(dict(p, reply_user_id=2), ('1', 100), 110))
    def test_thread(self):
        self.assertTrue(other_thread([('1', 90), ('2', 95), ('1', 99)], 100))
        self.assertFalse(other_thread([('1', 90), ('2', 95), ('3', 99)], 100))
        self.assertFalse(other_thread([('1', 10), ('2', 95), ('1', 99)], 100))
    def test_address(self):
        self.assertTrue(addressed_elsewhere({'reply_user_id': 2}))
        self.assertFalse(addressed_elsewhere({'reply_user_id': 2, 'at_me': True}))
    def test_emotion(self):
        self.assertEqual(emotional_score({'_emotion_observation': {'attributed_to':'self','help_request':True}}, .1), .65)
        self.assertEqual(emotional_score({'_emotion_observation': {'attributed_to':'other','help_request':True}}, .1), .1)
        self.assertEqual(emotional_score({'_emotion_observation': {'attributed_to':'self','aversion':True}}, .4), .08)

if __name__ == '__main__': unittest.main()
