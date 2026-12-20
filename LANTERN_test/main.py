from config import *
from stage_1_function import *
from generate_prompt import *
from stage_1_approch import *

# from metamorphic_test import run_metamorphic_tests


if __name__ == "__main__":
  import argparse
  parser = argparse.ArgumentParser()
  parser.add_argument("--phase", choices=["algo", "test", "all"], default="all",
                      help="algo: algorithm only / test: test execution only / all: both")
  parser.add_argument("--k", type=int, default=1,
                      help="Number of generated test cases per static path")
  parser.add_argument("--test-mode", choices=["auto", "v1", "v2"], default="auto",
                      help="Explicit differential-test mode; auto keeps legacy baseline detection")
  args = parser.parse_args()

  random.seed(42)
  
  api_names = read_file(f"../documentation/lib_api/{lib_name}_APIdef.txt")


  if args.phase in ("algo", "all"):
      from strict_ablation import active, doc_only, document_boundaries
      if active():
          if doc_only():
              generate_api_conditions(api_names)
              base_condition_filter(api_names)
              api_names = read_file(f"../documentation/lib_api/{lib_name}_APIdef.txt")
              check_condition_filter(api_names)
              document_boundaries(api_names)
          # Code-only deliberately bypasses the entire documentation pipeline.
          # Doc-only does not prune/select combinations using static paths.
          generate_test_cases(api_names, k=args.k)
          if args.phase == "algo":
              raise SystemExit(0)
  if args.phase in ("algo", "all") and not active():
      # ==========================================
      
      # ==========================================

      
      generate_api_conditions(api_names)
      print("generate_api_conditions")

      
      base_condition_filter(api_names)
      print("base_condition_filter")

      # base_condition_filter may remove APIs whose combinations are empty.
      # Refresh the list so every downstream stage uses the same API set.
      api_names = read_file(f"../documentation/lib_api/{lib_name}_APIdef.txt")

      
      check_condition_filter(api_names)
      print("check_condition_filter")


      cut_combinations(api_names)
      print("cut_combinations")

      
      generate_api_boundary(api_names)
      print("generate_api_boundary")


      generate_test_cases(api_names, k=args.k)
      print("generate_test_cases")

  if args.phase in ("test", "all"):
      # ==========================================
      
      # ==========================================

      
      run_test_cases(K=args.k, mode=args.test_mode)

      # run_test_cases(K=100)
