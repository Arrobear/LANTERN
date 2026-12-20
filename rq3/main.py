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
  parser.add_argument("--k", type=int, default=500,
                      help="Number of test cases per API (K)")
  args = parser.parse_args()

  random.seed(42)
  
  api_names = read_file(f"../documentation/lib_api/{lib_name}_APIdef.txt")


  if args.phase in ("algo", "all"):
      # ==========================================
      
      # ==========================================

      
      generate_api_conditions(api_names)
      print("generate_api_conditions")

      
      base_condition_filter(api_names)
      print("base_condition_filter")

      
      check_condition_filter(api_names)
      print("check_condition_filter")


      cut_combinations(api_names)
      print("cut_combinations")

      
      generate_api_boundary(api_names)
      print("generate_api_boundary")

      
      generate_default_inputs(api_names)
      print("generate_default_inputs")

      
      generate_api_input(api_names)
      print("generate_api_input")

      
      generate_test_cases(api_names)
      print("generate_test_cases")

  if args.phase in ("test", "all"):
      # ==========================================
      
      # ==========================================

      
      run_test_cases(K=args.k)

      # run_test_cases(K=100)

