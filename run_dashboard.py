import multiprocessing

if __name__ == '__main__':
    multiprocessing.freeze_support()
    from app.launcher import main
    main()
