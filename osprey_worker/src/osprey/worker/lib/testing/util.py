from time import sleep, time


def wait_for_condition(condition, max_wait=2):
    start_time = time()
    while not condition():
        if time() - start_time > max_wait:
            raise Exception(f'Timed out after {max_wait}s.')
        sleep(0.001)
