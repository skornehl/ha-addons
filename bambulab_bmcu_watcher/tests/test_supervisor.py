import threading

from bmcu_watcher.supervisor import BackgroundCaller


def test_worker_survives_any_error():
    caller = BackgroundCaller()
    caller.start()
    done = threading.Event()

    def broken():
        raise KeyError("unexpected")

    caller.submit("broken", broken)
    caller.submit("next", done.set)
    assert done.wait(2)
    caller.stop()
